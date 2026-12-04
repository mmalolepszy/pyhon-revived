import json
from pathlib import Path
from typing import Any

import pytest

from pyhon.appliance import HonAppliance
from pyhon.connection.api import TestAPI as FakeAPI
from pyhon.connection import mqtt as mqtt_module
from pyhon.connection.mqtt import MQTTClient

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

    def notify(self) -> None:
        self.notified += 1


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


async def test_presence_reaches_every_zone_and_base(hon: FakeHon) -> None:
    client = client_for(hon)
    handle(client, DISCONNECTED, {"disconnectReason": "CONNECTION_LOST"})
    assert [a.connection for a in hon.appliances] == [False, False, False]
    assert hon.notified == 1


async def test_unknown_topic_is_ignored(hon: FakeHon) -> None:
    client = client_for(hon)
    change = {"parName": "tempSelZ2", "parOldVal": "8", "parNewVal": "10"}
    handle(client, OTHER, {"parameters": [change]})
    assert [value(a, "tempSelZ2") for a in hon.appliances] == ["8", "8", "8"]
    assert hon.notified == 0


class FakeFuture:  # pylint: disable=too-few-public-methods
    def __init__(self, result: Any) -> None:
        self._result = result

    def result(self, _timeout: float) -> Any:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class FakeAck:  # pylint: disable=too-few-public-methods
    def __init__(self, codes: list[int]) -> None:
        self.reason_codes = codes


class FakeMqtt:
    def __init__(self, sub_codes: list[int] | None = None) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.sub_codes = [0] if sub_codes is None else sub_codes
        self.unsubscribe_error: Exception | None = None

    def subscribe(self, packet: Any) -> FakeFuture:
        self.calls.append(("sub", [s.topic_filter for s in packet.subscriptions]))
        return FakeFuture(FakeAck(self.sub_codes))

    def unsubscribe(self, packet: Any) -> FakeFuture:
        self.calls.append(("unsub", list(packet.topic_filters)))
        return FakeFuture(self.unsubscribe_error or FakeAck([0]))


def connected_client(hon: FakeHon, fake: FakeMqtt) -> MQTTClient:
    # pylint: disable=protected-access
    client = client_for(hon)
    client._client = fake  # type: ignore[assignment]
    client._subscribed = False
    client._subscribed_at = 0.0
    return client


async def test_subscribe_once_per_topic_and_record_time(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt()
    client = connected_client(hon, fake)
    client._subscribe_appliances()
    assert fake.calls == [("sub", [TOPIC]), ("sub", [DISCONNECTED])]
    assert client._subscribed
    assert client._subscribed_at > 0
    assert not client._resubscribe_due()


async def test_refused_subscription_leaves_client_unsubscribed(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    client = connected_client(hon, FakeMqtt(sub_codes=[0x87]))
    client._subscribe_appliances()
    assert not client._subscribed


async def test_resubscribe_due_after_interval(
    hon: FakeHon, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pylint: disable=protected-access
    client = connected_client(hon, FakeMqtt())
    client._subscribe_appliances()
    now = mqtt_module.time.monotonic()
    monkeypatch.setattr(
        mqtt_module.time,
        "monotonic",
        lambda: now + mqtt_module.RESUBSCRIBE_INTERVAL,
    )
    assert client._resubscribe_due()


async def test_refresh_unsubscribes_then_subscribes_again(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt()
    client = connected_client(hon, fake)
    client._subscribe_appliances()
    fake.calls.clear()
    client._refresh_subscriptions()
    assert fake.calls == [
        ("unsub", [TOPIC, DISCONNECTED]),
        ("sub", [TOPIC]),
        ("sub", [DISCONNECTED]),
    ]
    assert client._subscribed


async def test_failed_unsubscribe_hands_back_to_watchdog(hon: FakeHon) -> None:
    # pylint: disable=protected-access
    fake = FakeMqtt()
    client = connected_client(hon, fake)
    client._subscribe_appliances()
    fake.unsubscribe_error = RuntimeError("timeout")
    client._refresh_subscriptions()
    assert not client._subscribed
