import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from pyhon.appliance import HonAppliance
from pyhon.connection.api import TestAPI as FakeAPI
from pyhon.connection import mqtt as mqtt_module
from pyhon.connection.mqtt import MQTTClient
from pyhon.hon import Hon

TOPIC = "haier/things/aa-bb-cc-dd-ee-ff/event/appliancestatus/update"
DISCONNECTED = "$aws/events/presence/disconnected/aa-bb-cc-dd-ee-ff"
OTHER = "haier/things/11-22-33-44-55-66/event/appliancestatus/update"
INFO = {
    "applianceTypeName": "WC",
    "applianceModelId": 1,
    "nickName": "Wine cellar",
    "macAddress": "aa-bb-cc-dd-ee-ff",
    "zone": "2",
    "topics": {"subscribe": [TOPIC, DISCONNECTED]},
}


class FakeHon:  # pylint: disable=too-few-public-methods
    def __init__(self, appliances: list[HonAppliance]) -> None:
        self.appliances = appliances
        self.notified = 0
        self.finished: list[str] = []

    def notify(self) -> None:
        self.notified += 1

    def cycle_finished(self, mac: str) -> None:
        self.finished.append(mac)


@pytest.fixture(name="hon")
async def fixture_hon(tmp_path: Path) -> FakeHon:
    data = tmp_path / "wc_1"
    data.mkdir()
    (data / "appliance_data.json").write_text(json.dumps(INFO))
    (data / "commands.json").write_text(json.dumps({}))
    parameters = {"tempSel": "16", "tempSelZ2": "8", "lightStatus": "0"}
    attributes = {
        "shadow": {"parameters": {k: {"parNewVal": v} for k, v in parameters.items()}}
    }
    (data / "attributes.json").write_text(json.dumps(attributes))
    appliances = []
    # Same order as Hon.setup: the zone clones first, then the base appliance
    for zone in (1, 2, 0):
        appliance = HonAppliance(FakeAPI(tmp_path), dict(INFO), zone=zone)
        await appliance.load_attributes()
        appliances.append(appliance)
    return FakeHon(appliances)


def client_for(hon: FakeHon) -> MQTTClient:
    # pylint: disable=protected-access
    client = MQTTClient.__new__(MQTTClient)
    client._hon = hon  # type: ignore[assignment]
    client._appliances = hon.appliances
    # Same defaults as MQTTClient.__init__ (bypassed by __new__ above).
    client._loop = None
    client._closed = False
    client._watchdog_task = None
    client._client = None
    client._connection = False
    client._subscribed = False
    client._subscribe_task = None
    client._generation = 0
    client._renewal = None
    client._connected_at = None
    client._next_renewal_try = 0.0
    client._event_ids = {}
    client._offline_since_event = set()
    return client


def handle(client: MQTTClient, topic: str, payload: dict[str, Any]) -> None:
    client._handle_message(topic, payload)  # pylint: disable=protected-access


def value(appliance: HonAppliance, key: str) -> str:
    return str(appliance.attributes["parameters"][key])


async def test_status_update_reaches_every_zone_and_base(hon: FakeHon) -> None:
    client = client_for(hon)
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    handle(client, TOPIC, {"parameters": [change]})
    assert [a.zone for a in hon.appliances] == [1, 2, 0]
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["10", "10", "10"]
    assert hon.notified == 1


@pytest.mark.parametrize(
    ("old", "new", "finished"),
    [("2", "7", True), ("7", "7", False), ("7", "1", False), ("2", "3", False)],
)
async def test_cycle_end_is_reported_once(
    hon: FakeHon, old: str, new: str, finished: bool
) -> None:
    client = client_for(hon)
    change = {"parName": "machMode", "parOldVal": old, "parNewVal": new}
    handle(client, TOPIC, {"parameters": [change]})
    assert hon.finished == (["aa-bb-cc-dd-ee-ff"] if finished else [])


async def test_presence_reaches_every_zone_and_base(hon: FakeHon) -> None:
    client = client_for(hon)
    handle(client, DISCONNECTED, {"disconnectReason": "CONNECTION_LOST"})
    assert [a.connection for a in hon.appliances] == [False, False, False]
    assert hon.notified == 1


async def test_ref_status_update_without_intelligence_mode_notifies(
    tmp_path: Path,
) -> None:
    info = {
        "applianceTypeName": "REF",
        "applianceModelId": 1,
        "nickName": "Fridge",
        "macAddress": "aa-bb-cc-dd-ee-ff",
        "zone": "0",
        "topics": {"subscribe": [TOPIC]},
    }
    data = tmp_path / "ref_1"
    data.mkdir()
    (data / "appliance_data.json").write_text(json.dumps(info))
    (data / "commands.json").write_text(json.dumps({}))
    parameters = {"doorStatusZ1": "1", "door2StatusZ1": "1", "holidayMode": "0"}
    attributes = {
        "shadow": {"parameters": {k: {"parNewVal": v} for k, v in parameters.items()}}
    }
    (data / "attributes.json").write_text(json.dumps(attributes))
    appliance = await HonAppliance(FakeAPI(tmp_path), dict(info), zone=0).create()
    await appliance.load_attributes()
    hon = FakeHon([appliance])
    client = client_for(hon)
    change = {"parName": "doorStatusZ1", "parOldVal": "1", "parNewVal": "0"}
    handle(client, TOPIC, {"parameters": [change]})
    assert value(appliance, "doorStatusZ1") == "0"
    assert appliance.attributes["modeZ1"] == "no_mode"
    assert appliance.attributes["modeZ2"] == "no_mode"
    assert hon.notified == 1


async def test_unknown_topic_is_ignored(hon: FakeHon) -> None:
    client = client_for(hon)
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    handle(client, OTHER, {"parameters": [change]})
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["8", "8", "8"]
    assert hon.notified == 0


def publish_event(topic: str, payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        publish_packet=SimpleNamespace(
            topic=topic,
            payload=json.dumps(payload).encode(),
        )
    )


async def test_publish_received_runs_on_event_loop(hon: FakeHon) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    client._loop = asyncio.get_running_loop()
    thread_ids: list[int] = []

    def notify() -> None:
        thread_ids.append(threading.get_ident())

    hon.notify = notify  # type: ignore[method-assign]
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    event = publish_event(TOPIC, {"parameters": [change]})
    # AWS CRT invokes the callback on a worker thread; the message must still
    # be handled on the owning event loop.
    await asyncio.to_thread(client._on_publish_received, event)
    await asyncio.sleep(0)
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["10", "10", "10"]
    assert thread_ids == [threading.get_ident()]


async def test_late_publish_after_close_is_ignored(hon: FakeHon) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    client._loop = asyncio.get_running_loop()
    await client.close()
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    event = publish_event(TOPIC, {"parameters": [change]})
    client._on_publish_received(event)
    await asyncio.sleep(0)
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["8", "8", "8"]
    assert hon.notified == 0
    # Direct dispatch after close is also a no-op.
    client._process_publish(event)
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["8", "8", "8"]
    assert hon.notified == 0


async def test_close_cancels_watchdog_and_stops_client(hon: FakeHon) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    transport = Mock()
    client._client = transport
    watchdog = asyncio.create_task(asyncio.sleep(999))
    client._watchdog_task = watchdog
    await client.close()
    await client.close()
    assert watchdog.cancelled()
    assert client._watchdog_task is None
    transport.stop.assert_called_once()
    assert client._client is None
    assert client._closed is True


async def test_hon_close_closes_mqtt_client_then_api() -> None:
    hon = Hon()
    mqtt_client = SimpleNamespace(close=AsyncMock())
    api = SimpleNamespace(close=AsyncMock())
    # pylint: disable=protected-access
    hon._mqtt_client = mqtt_client
    hon._api = api
    calls = Mock()
    calls.attach_mock(mqtt_client.close, "mqtt")
    calls.attach_mock(api.close, "api")
    hon.subscribe_updates(Mock())
    await hon.close()
    assert [entry[0] for entry in calls.mock_calls] == ["mqtt", "api"]
    mqtt_client.close.assert_awaited_once()
    api.close.assert_awaited_once()
    assert hon._mqtt_client is None
    assert hon._notify_function is None


async def test_queued_publish_is_ignored_after_close(hon: FakeHon) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    client._loop = asyncio.get_running_loop()
    change = {"parName": "tempSelZ2", "parNewVal": "10"}
    client._on_publish_received(publish_event(TOPIC, {"parameters": [change]}))
    await client.close()
    await asyncio.sleep(0)
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["8", "8", "8"]
    assert hon.notified == 0


async def test_hon_close_closes_api_when_mqtt_close_fails() -> None:
    hon = Hon()
    # pylint: disable=protected-access
    hon._mqtt_client = SimpleNamespace(
        close=AsyncMock(side_effect=RuntimeError("stop failed"))
    )
    hon._api = SimpleNamespace(close=AsyncMock())
    callback = Mock()
    hon.subscribe_updates(callback)
    with pytest.raises(RuntimeError, match="stop failed"):
        await hon.close()
    hon._api.close.assert_awaited_once()
    hon.notify()
    callback.assert_not_called()


async def test_create_captures_owning_event_loop(hon: FakeHon) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    client._start = AsyncMock()
    client.start_watchdog = AsyncMock()
    assert await client.create() is client
    assert client._loop is asyncio.get_running_loop()
    client._start.assert_awaited_once()
    client.start_watchdog.assert_awaited_once()


async def test_dispatch_preserves_error_logging_and_next_message(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    client = client_for(hon)
    # pylint: disable=protected-access
    client._loop = asyncio.get_running_loop()
    malformed = publish_event(TOPIC, {})
    malformed.publish_packet.payload = b"not json"
    client._on_publish_received(malformed)
    change = {"parName": "tempSelZ2", "parNewVal": "10"}
    client._on_publish_received(publish_event(TOPIC, {"parameters": [change]}))
    await asyncio.sleep(0)
    assert "MQTT message handling failed" in caplog.text
    assert "not json" in caplog.text
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["10", "10", "10"]
    assert hon.notified == 1


class FakeFuture:  # pylint: disable=too-few-public-methods
    def __init__(self, result: Any) -> None:
        self._result = result

    def result(self, _timeout: float) -> Any:
        return self._result


class FakeAck:  # pylint: disable=too-few-public-methods
    def __init__(self, codes: list[int]) -> None:
        self.reason_codes = codes


class FakeMqtt:  # pylint: disable=too-few-public-methods
    def __init__(self, refused: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.refused = refused or {}

    def subscribe(self, packet: Any) -> FakeFuture:
        topics = [s.topic_filter for s in packet.subscriptions]
        self.calls.append(topics)
        return FakeFuture(FakeAck([self.refused.get(t, 0) for t in topics]))


def connected_client(hon: FakeHon, fake: FakeMqtt) -> MQTTClient:
    # pylint: disable=protected-access
    client = client_for(hon)
    client._client = fake  # type: ignore[assignment]
    client._subscribed = False
    return client


async def test_subscribe_once_per_shared_topic(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt()
    client = connected_client(hon, fake)
    client._subscribe_appliances()
    assert fake.calls == [[TOPIC], [DISCONNECTED]]
    assert client._subscribed


async def test_refused_topic_is_logged_and_others_still_subscribed(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt(refused={TOPIC: 0x87})
    client = connected_client(hon, fake)
    with caplog.at_level(logging.WARNING):
        client._subscribe_appliances()
    assert fake.calls == [[TOPIC], [DISCONNECTED]]
    assert client._subscribed
    records = [r for r in caplog.records if r.name == "pyhon.connection.mqtt"]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert TOPIC in records[0].getMessage()
    assert "135" in records[0].getMessage()


async def test_subscribe_error_leaves_client_unsubscribed(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    class Broken(FakeMqtt):  # pylint: disable=too-few-public-methods
        def subscribe(self, packet: Any) -> FakeFuture:
            raise RuntimeError("timeout")

    client = connected_client(hon, Broken())
    client._subscribe_appliances()
    assert not client._subscribed


def test_client_sets_short_keep_alive(
    hon: FakeHon, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pylint: disable=protected-access
    built: dict[str, Any] = {}
    monkeypatch.setattr(
        mqtt_module.mqtt5_client_builder,
        "websockets_with_custom_authorizer",
        lambda **kwargs: built.update(kwargs),
    )
    client = client_for(hon)
    client._mobile_id = "mobile"
    client._build_mqtt_client("token", "id", 1)
    assert built["keep_alive_interval_sec"] == mqtt_module.KEEP_ALIVE_INTERVAL == 60


def status(event_id: int, value_: str = "10") -> dict[str, Any]:
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": value_}
    return {"parameters": [change], "eventId": str(event_id)}


def mqtt_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "pyhon.connection.mqtt"]


async def test_event_id_gap_is_logged_as_warning(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    client = client_for(hon)
    with caplog.at_level(logging.INFO):
        handle(client, TOPIC, status(100))
        handle(client, TOPIC, status(101))
        handle(client, TOPIC, status(104))
    missed = [r for r in mqtt_records(caplog) if "missed" in r.getMessage()]
    assert [r.levelno for r in missed] == [logging.WARNING]
    assert "2 MQTT messages missed (eventId 101 -> 104)" in missed[0].getMessage()


async def test_event_id_gap_while_appliance_offline_is_info(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    client = client_for(hon)
    with caplog.at_level(logging.INFO):
        handle(client, TOPIC, status(100))
        handle(client, DISCONNECTED, {"disconnectReason": "CONNECTION_LOST"})
        handle(client, TOPIC, status(103))
        handle(client, TOPIC, status(105))
    missed = [r for r in mqtt_records(caplog) if "missed" in r.getMessage()]
    # The first gap covers the appliance being offline, the second one does not
    assert [r.levelno for r in missed] == [logging.INFO, logging.WARNING]


async def test_event_id_reset_is_not_a_gap(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    client = client_for(hon)
    with caplog.at_level(logging.INFO):
        handle(client, TOPIC, status(251))
        handle(client, TOPIC, status(0))
        handle(client, TOPIC, status(1))
    assert not [r for r in mqtt_records(caplog) if "missed" in r.getMessage()]


async def test_duplicate_message_is_ignored(hon: FakeHon) -> None:
    client = client_for(hon)
    handle(client, TOPIC, status(100, "10"))
    # The same message from the second client while the connection is renewed
    handle(client, TOPIC, status(100, "12"))
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["10", "10", "10"]
    assert hon.notified == 1


async def test_message_without_event_id_is_handled(hon: FakeHon) -> None:
    client = client_for(hon)
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    handle(client, TOPIC, {"parameters": [change]})
    handle(client, TOPIC, {"parameters": [change]})
    assert hon.notified == 2


async def test_connection_success_subscribes_without_watchdog(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt()
    client = connected_client(hon, fake)
    client._loop = asyncio.get_running_loop()
    settings = SimpleNamespace(negotiated_settings=None)
    await asyncio.to_thread(client._on_lifecycle_connection_success, settings, 0)
    await asyncio.sleep(0)
    assert client._subscribe_task is not None
    await client._subscribe_task
    assert fake.calls == [[TOPIC], [DISCONNECTED]]
    assert client._subscribed
    assert client._connection


async def test_events_of_a_replaced_client_are_ignored(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    # pylint: disable=protected-access
    client = connected_client(hon, FakeMqtt())
    client._generation = 2
    client._connection = True
    client._subscribed = True
    with caplog.at_level(logging.WARNING):
        client._on_lifecycle_disconnection(SimpleNamespace(), 1)
        client._on_lifecycle_connection_success(
            SimpleNamespace(negotiated_settings=None), 1
        )
    assert client._connection and client._subscribed
    assert not mqtt_records(caplog)


async def test_unexpected_disconnection_is_a_warning(
    hon: FakeHon, caplog: pytest.LogCaptureFixture
) -> None:
    # pylint: disable=protected-access
    client = connected_client(hon, FakeMqtt())
    client._connection = True
    with caplog.at_level(logging.WARNING):
        client._on_lifecycle_disconnection(SimpleNamespace(), 0)
    assert not client._connection
    assert [r.levelno for r in mqtt_records(caplog)] == [logging.WARNING]


def renewal_client(
    hon: FakeHon, monkeypatch: pytest.MonkeyPatch, connects: bool
) -> tuple[MQTTClient, Mock, Mock]:
    # pylint: disable=protected-access
    old, new = Mock(), Mock()
    new.subscribe = FakeMqtt().subscribe
    client = connected_client(hon, old)  # type: ignore[arg-type]
    client._loop = asyncio.get_running_loop()
    client._connection = client._subscribed = True
    client._api = SimpleNamespace(  # type: ignore[assignment]
        auth=SimpleNamespace(authenticate=AsyncMock(), id_token="id"),
        load_aws_token=AsyncMock(return_value="aws"),
    )

    def build(_token: str, _id_token: str, generation: int) -> Mock:
        # The new client reports its connection attempt from a CRT thread
        def start() -> None:
            callback = (
                client._on_lifecycle_connection_success
                if connects
                else client._on_lifecycle_connection_failure
            )
            data = SimpleNamespace(negotiated_settings=None, connack_packet=None)
            threading.Thread(target=callback, args=(data, generation)).start()

        new.start = Mock(side_effect=start)
        return new

    monkeypatch.setattr(client, "_build_mqtt_client", build)
    return client, old, new


async def test_renewal_switches_to_new_client_before_stopping_old(
    hon: FakeHon, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pylint: disable=protected-access
    client, old, new = renewal_client(hon, monkeypatch, connects=True)
    await client._renew()
    client._api.auth.authenticate.assert_awaited_once()
    assert client._client is new
    assert client._generation == 1
    assert client._connection and client._subscribed
    assert client._connected_at is not None
    old.stop.assert_called_once()
    new.stop.assert_not_called()
    # A late disconnection of the old client does not touch the new one
    client._on_lifecycle_disconnection(SimpleNamespace(), 0)
    assert client._connection


async def test_failed_renewal_keeps_old_client(
    hon: FakeHon, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pylint: disable=protected-access
    client, old, new = renewal_client(hon, monkeypatch, connects=False)
    await client._renew()
    assert client._client is old
    assert client._generation == 0
    assert client._connection and client._subscribed
    old.stop.assert_not_called()
    new.stop.assert_called_once()
    assert client._next_renewal_try > 0
    assert client._renewal is None


def test_renewal_due_after_limit() -> None:
    # pylint: disable=protected-access
    client = MQTTClient.__new__(MQTTClient)
    client._next_renewal_try = 0.0
    client._connected_at = None
    assert not client._renewal_due()
    client._connected_at = mqtt_module.time.time() - mqtt_module.RENEW_AFTER + 60
    assert not client._renewal_due()
    client._connected_at = mqtt_module.time.time() - mqtt_module.RENEW_AFTER
    assert client._renewal_due()
    client._next_renewal_try = mqtt_module.time.time() + 60
    assert not client._renewal_due()
