from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from hmac import compare_digest
from threading import Event, Thread
from typing import Annotated
from urllib.parse import urlparse

import paho.mqtt.client as mqtt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS, WriteApi
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import BaseModel, Field, FiniteFloat, ValidationError

INFLUX_URL = os.getenv("INFLUX_URL", "http://influxdb:8086")
INFLUX_TOKEN = os.getenv("INFLUX_TOKEN", "")
INFLUX_ORG = os.getenv("INFLUX_ORG", "")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "")
MQTT_BROKER_URL = os.getenv("MQTT_BROKER_URL", "mqtt://mqtt:1883")
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "home/power")
MQTT_TLS_CA_CERT = os.getenv("MQTT_TLS_CA_CERT")
MQTT_GATEWAY_CLIENT_ID = os.getenv("MQTT_GATEWAY_CLIENT_ID", "homeiot-gateway")
MQTT_SESSION_EXPIRY_SECONDS = 7 * 24 * 60 * 60
MQTT_RETRY_SECONDS = 2
READINGS_API_TOKEN = os.getenv("READINGS_API_TOKEN", "")

logger = logging.getLogger("uvicorn.error")
readings_bearer = HTTPBearer(auto_error=False)


class PowerReading(BaseModel):
    meter: str = Field(description="Logical meter name, e.g. 'home'")
    power_w: FiniteFloat = Field(description="Instantaneous power in watts")
    energy_import_kwh: FiniteFloat | None = Field(
        default=None, description="Cumulative imported energy in kWh"
    )
    measured_at: datetime | None = Field(
        default=None, description="UTC timestamp supplied by the device"
    )


def _write_to_influx(write_api: WriteApi, reading: PowerReading) -> None:
    point = (
        Point("smartmeter_power")
        .tag("meter", reading.meter)
        .field("power_w", reading.power_w)
    )
    if reading.energy_import_kwh is not None:
        point.field("energy_import_kwh", reading.energy_import_kwh)
    if reading.measured_at is not None:
        point.time(reading.measured_at)

    write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)


def _handle_message(
    client: mqtt.Client, write_api: WriteApi, message: mqtt.MQTTMessage
) -> None:
    try:
        reading = PowerReading.model_validate_json(message.payload)
    except ValidationError:
        logger.warning(
            "無効な MQTT メッセージを破棄: topic=%s mid=%s", message.topic, message.mid
        )
    else:
        try:
            _write_to_influx(write_api, reading)
        except Exception as exc:
            logger.error(
                "InfluxDB 書き込み失敗。MQTT を再接続します: mid=%s error=%s status=%s",
                message.mid,
                type(exc).__name__,
                getattr(exc, "status", None),
            )
            # The broker redelivers the unacknowledged message when the session resumes.
            client.disconnect()
            return
        logger.info("MQTT 受信 -> Influx 書き込み完了: %s", reading)

    if client.ack(message.mid, message.qos) != mqtt.MQTT_ERR_SUCCESS:
        logger.warning("MQTT の受信確認を送れませんでした: mid=%s", message.mid)
        client.disconnect()


def _build_mqtt_client(
    write_api: WriteApi, stopping: Event
) -> tuple[mqtt.Client, str, int] | None:
    parsed = urlparse(MQTT_BROKER_URL)
    if not parsed.hostname:
        logger.error("MQTT_BROKER_URL のホストが不正です")
        return None

    host = parsed.hostname
    use_tls = parsed.scheme in ("mqtts", "ssl", "tls")
    port = parsed.port or (8883 if use_tls else 1883)
    if not MQTT_GATEWAY_CLIENT_ID.strip():
        raise ValueError("MQTT_GATEWAY_CLIENT_ID must be non-empty")
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=MQTT_GATEWAY_CLIENT_ID,
        protocol=mqtt.MQTTv5,
        reconnect_on_failure=False,
        manual_ack=True,
    )
    if parsed.username or parsed.password:
        client.username_pw_set(parsed.username, parsed.password or None)
    if use_tls:
        client.tls_set(ca_certs=MQTT_TLS_CA_CERT)

    def on_connect(
        client: mqtt.Client,
        _userdata: object,
        _flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if stopping.is_set():
            client.disconnect()
        elif reason_code.is_failure:
            logger.error("MQTT 接続に失敗: %s", reason_code)
        else:
            client.subscribe(
                MQTT_TOPIC, options=mqtt.SubscribeOptions(qos=1, retainHandling=1)
            )
            logger.info("MQTT 接続完了: %s:%s / topic=%s", host, port, MQTT_TOPIC)

    def on_message(
        client: mqtt.Client, _userdata: object, message: mqtt.MQTTMessage
    ) -> None:
        _handle_message(client, write_api, message)

    client.on_connect = on_connect
    client.on_message = on_message
    return client, host, port


def _run_mqtt(client: mqtt.Client, host: str, port: int, stopping: Event) -> None:
    properties = Properties(PacketTypes.CONNECT)
    properties.SessionExpiryInterval = MQTT_SESSION_EXPIRY_SECONDS
    properties.ReceiveMaximum = 1
    while not stopping.is_set():
        try:
            client.connect_async(host, port, clean_start=False, properties=properties)
            if not stopping.is_set():
                client.loop_forever()
        except OSError as exc:
            logger.warning("MQTT 接続を再試行します: %s:%s (%s)", host, port, exc)
        if stopping.wait(MQTT_RETRY_SECONDS):
            break


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    with InfluxDBClient(
        url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG, timeout=5000
    ) as influx:
        with influx.write_api(write_options=SYNCHRONOUS) as write_api:
            app.state.write_api = write_api
            stopping = Event()
            session = _build_mqtt_client(write_api, stopping)
            app.state.mqtt_client = session[0] if session else None
            worker = None
            if session:
                worker = Thread(
                    target=_run_mqtt,
                    args=(*session, stopping),
                    name="homeiot-mqtt",
                    daemon=True,
                )
                worker.start()
            try:
                yield
            finally:
                stopping.set()
                if session and worker:
                    session[0].disconnect()
                    worker.join()


app = FastAPI(title="Home IoT Server", version="0.2.0", lifespan=lifespan)


def _require_readings_token(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(readings_bearer)
    ],
) -> None:
    if not READINGS_API_TOKEN:
        raise HTTPException(status_code=404)
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), READINGS_API_TOKEN.encode()
    ):
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Bearer"})


@app.get("/health", tags=["meta"])
def health(request: Request) -> dict[str, str | bool]:
    """ヘルスチェック用の軽量エンドポイント。"""
    return {
        "status": "ok",
        "influx_url": INFLUX_URL,
        "mqtt_connected": bool(request.app.state.mqtt_client),
    }


@app.post("/readings", tags=["power"], dependencies=[Depends(_require_readings_token)])
def ingest_reading(reading: PowerReading, request: Request) -> dict[str, str]:
    """HTTP 経由の読み取りデータも InfluxDB に反映する。"""
    _write_to_influx(request.app.state.write_api, reading)
    return {"status": "written"}
