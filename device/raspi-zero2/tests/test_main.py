import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock

import homeiot_device_raspi.main as main
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode


class DummyClient:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.username = None
        self.password = None
        self.connect_args = None
        self.loop_started = False
        self.reconnect_delays = None
        self.on_connect = None
        self.on_disconnect = None
        self.tls_kwargs = None

    def username_pw_set(self, username, password=None):
        self.username = username
        self.password = password

    def reconnect_delay_set(self, min_delay, max_delay):
        self.reconnect_delays = (min_delay, max_delay)

    def connect_async(self, host, port):
        self.connect_args = (host, port)

    def loop_start(self):
        self.loop_started = True

    def tls_set(self, **kwargs):
        self.tls_kwargs = kwargs


def test_validate_required_env_missing(monkeypatch):
    monkeypatch.setattr(main, "rbid", None)
    monkeypatch.setattr(main, "pwd", "pwd")
    monkeypatch.setattr(main, "dev", "dev")

    try:
        main.validate_required_env()
    except SystemExit:
        return
    raise AssertionError("Expected SystemExit when required env is missing")


def test_validate_required_env_ok(monkeypatch):
    monkeypatch.setattr(main, "rbid", "rbid")
    monkeypatch.setattr(main, "pwd", "pwd")
    monkeypatch.setattr(main, "dev", "/dev/ttyUSB0")

    main.validate_required_env()


def test_build_mqtt_client_missing_url(monkeypatch):
    monkeypatch.setattr(main, "MQTT_BROKER_URL", None)

    assert main.build_mqtt_client() is None


def test_build_mqtt_client_invalid_url(monkeypatch):
    monkeypatch.setattr(main, "MQTT_BROKER_URL", "mqtt://")

    assert main.build_mqtt_client() is None


def test_build_mqtt_client_valid_url(monkeypatch):
    monkeypatch.setattr(main.mqtt, "Client", DummyClient)
    monkeypatch.setattr(main, "MQTT_BROKER_URL", "mqtt://user:pass@localhost:1884")

    client = main.build_mqtt_client()

    assert isinstance(client, DummyClient)
    assert client.username == "user"
    assert client.password == "pass"
    assert client.connect_args == ("localhost", 1884)
    assert client.loop_started is True
    assert client.reconnect_delays == (1, 60)
    assert client.on_connect is not None
    assert client.on_disconnect is not None


def test_build_mqtt_client_tls(monkeypatch):
    monkeypatch.setattr(main.mqtt, "Client", DummyClient)
    monkeypatch.setattr(main, "MQTT_BROKER_URL", "mqtts://user:pass@localhost")
    monkeypatch.setattr(main, "MQTT_TLS_CA_CERT", "/tmp/ca.crt")

    client = main.build_mqtt_client()

    assert isinstance(client, DummyClient)
    assert client.connect_args == ("localhost", 8883)
    assert client.tls_kwargs == {"ca_certs": "/tmp/ca.crt"}


def test_mqtt_disconnect_callback_accepts_paho_v2_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.mqtt, "Client", DummyClient)
    monkeypatch.setattr(main, "MQTT_BROKER_URL", "mqtt://localhost")
    warning = Mock()
    monkeypatch.setattr(main.logger, "warning", warning)

    client = main.build_mqtt_client()
    assert isinstance(client, DummyClient)
    assert client.on_disconnect is not None
    client.on_disconnect(
        client,
        None,
        main.mqtt.DisconnectFlags(is_disconnect_packet_from_server=False),
        ReasonCode(PacketTypes.DISCONNECT, identifier=128),
        None,
    )

    warning.assert_called_once()
    assert warning.call_args.args[1] == 128


def test_measurement_includes_utc_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    meter = MagicMock()
    meter.__enter__.return_value.get_instantaneous_power.return_value = 257
    meter.__enter__.return_value.get_measured_cumulative_energy.return_value = 12.5
    client = Mock()
    monkeypatch.setattr(main, "validate_required_env", lambda: None)
    monkeypatch.setattr(main, "build_mqtt_client", lambda: client)
    monkeypatch.setattr(main.momonga, "Momonga", Mock(return_value=meter))
    monkeypatch.setattr(main.time, "sleep", Mock(side_effect=KeyboardInterrupt))

    main.main()

    payload = json.loads(client.publish.call_args.args[1])
    assert payload["power_w"] == 257.0
    assert payload["energy_import_kwh"] == 12.5
    assert datetime.fromisoformat(payload["measured_at"]).utcoffset() == timedelta(0)
    assert client.publish.call_args.kwargs["qos"] == 1
