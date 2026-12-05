import json
from unittest.mock import Mock

import paho.mqtt.client as mqtt
import pytest
from fastapi.testclient import TestClient
from homeiot_mqtt_gateway import main

READING = {
    "meter": "home",
    "power_w": 257.0,
    "energy_import_kwh": 5628.73,
    "measured_at": "2026-12-05T08:58:40Z",
}


@pytest.mark.parametrize(
    ("configured_token", "authorization", "expected"),
    [
        ("", None, 404),
        ("", "Bearer test-token", 404),
        ("test-token", None, 401),
        ("test-token", "Basic test-token", 401),
        ("test-token", "Bearer wrong-token", 401),
        ("test-token", "Bearer test-token", 200),
    ],
)
def test_readings_requires_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
    configured_token: str,
    authorization: str | None,
    expected: int,
) -> None:
    monkeypatch.setattr(main, "READINGS_API_TOKEN", configured_token)
    monkeypatch.setattr(main, "MQTT_BROKER_URL", "mqtt://")
    write = Mock()
    monkeypatch.setattr(main, "_write_to_influx", write)
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(main.app) as client:
        response = client.post("/readings", headers=headers, json=READING)

    assert response.status_code == expected
    if expected == 200:
        assert response.json() == {"status": "written"}
        assert write.call_args.args[1] == main.PowerReading.model_validate(READING)
    else:
        write.assert_not_called()


def test_mqtt_acknowledges_only_after_successful_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = Mock()
    calls.ack.return_value = mqtt.MQTT_ERR_SUCCESS
    monkeypatch.setattr(main, "_write_to_influx", calls.write)
    message = mqtt.MQTTMessage(7, b"home/power")
    message.qos = 1
    message.payload = json.dumps(READING).encode()
    write_api = Mock()

    main._handle_message(calls, write_api, message)

    assert [entry[0] for entry in calls.mock_calls] == ["write", "ack"]
    calls.write.assert_called_once_with(
        write_api, main.PowerReading.model_validate(READING)
    )
    calls.ack.assert_called_once_with(7, 1)


def test_mqtt_leaves_failed_write_unacknowledged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = Mock(side_effect=OSError("InfluxDB unavailable"))
    monkeypatch.setattr(main, "_write_to_influx", write)
    client = Mock()
    message = mqtt.MQTTMessage(7, b"home/power")
    message.qos = 1
    message.payload = json.dumps(READING).encode()

    main._handle_message(client, Mock(), message)

    write.assert_called_once()
    client.ack.assert_not_called()
    client.disconnect.assert_called_once_with()


def test_mqtt_discards_invalid_data_without_blocking_later_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = Mock()
    monkeypatch.setattr(main, "_write_to_influx", write)
    client = Mock()
    client.ack.return_value = mqtt.MQTT_ERR_SUCCESS
    message = mqtt.MQTTMessage(8, b"home/power")
    message.qos = 1
    message.payload = b'{"meter":"home","power_w":NaN}'

    main._handle_message(client, Mock(), message)

    write.assert_not_called()
    client.ack.assert_called_once_with(8, 1)
    client.disconnect.assert_not_called()
