import asyncio
import logging
import random
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from pyhon import exceptions, maintenance
from pyhon.appliance import HonAppliance
from pyhon.maintenance import MaintenanceRefresher

MAC = "aa-bb-cc-dd-ee-ff"
FILTER = {"filterCleaning": {"tot": 15, "count": 3, "remaining": 12, "percentage": 20}}
NEW_FILTER = {
    "filterCleaning": {"tot": 15, "count": 0, "remaining": 15, "percentage": 0}
}


class FakeAPI:  # pylint: disable=too-few-public-methods
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls = 0

    async def load_maintenance(self, _appliance: HonAppliance) -> dict[str, Any]:
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else NEW_FILTER
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)


class FakeHon:  # pylint: disable=too-few-public-methods
    def __init__(self) -> None:
        self.notified = 0

    def notify(self) -> None:
        self.notified += 1


def appliance(
    api: FakeAPI, data: dict[str, Any], zone: int = 0, mac: str = MAC
) -> HonAppliance:
    info = {"applianceTypeName": "DW", "macAddress": mac, "nickName": "DW"}
    result = HonAppliance(api, info, zone=zone)  # type: ignore[arg-type]
    result.update_maintenance(dict(data))
    return result


def refresher(*answers: Any) -> tuple[MaintenanceRefresher, FakeAPI, FakeHon]:
    api = FakeAPI(*answers)
    hon = FakeHon()
    appliances = [appliance(api, FILTER, zone=1), appliance(api, FILTER)]
    return MaintenanceRefresher(hon, appliances), api, hon  # type: ignore[arg-type]


async def test_refresh_updates_all_zone_copies_once() -> None:
    client, api, hon = refresher()
    group = client._appliances[MAC]  # pylint: disable=protected-access
    before = group[0].maintenance_read_at
    await client.refresh(MAC)
    assert api.calls == 1
    assert [a.maintenance for a in group] == [NEW_FILTER, NEW_FILTER]
    assert group[0].statistics["filterCleaning"] == NEW_FILTER["filterCleaning"]
    assert group[0].maintenance_read_at and before
    assert group[0].maintenance_read_at >= before
    assert hon.notified == 1


async def test_appliance_without_maintenance_is_not_polled() -> None:
    api = FakeAPI()
    client = MaintenanceRefresher(FakeHon(), [appliance(api, {})])  # type: ignore[arg-type]
    client.start()
    await client.refresh(MAC)
    client.cycle_finished(MAC)
    assert api.calls == 0
    assert not client._periodic_task  # pylint: disable=protected-access
    assert not client._pending  # pylint: disable=protected-access


async def test_failed_read_keeps_values_and_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, api, hon = refresher({}, exceptions.HonAuthenticationError("login"))
    with caplog.at_level(logging.WARNING):
        await client.refresh(MAC)
    group = client._appliances[MAC]  # pylint: disable=protected-access
    assert group[0].maintenance == FILTER
    assert hon.notified == 0
    assert "retry in 5 min" in caplog.text
    assert MAC in client._pending  # pylint: disable=protected-access
    await client.close()
    await client.refresh(MAC)
    assert "retry in 10 min" in caplog.text
    await client.close()
    assert api.calls == 2


async def test_rate_limit_pauses_reads() -> None:
    client, api, _ = refresher(exceptions.HonRateLimitError("429"))
    await client.refresh(MAC)
    await client.refresh(MAC)
    assert api.calls == 1
    assert not client._pending  # pylint: disable=protected-access


async def test_daily_limit() -> None:
    client, api, _ = refresher()
    for _ in range(maintenance.DAILY_LIMIT + 2):
        await client.refresh(MAC)
    assert api.calls == maintenance.DAILY_LIMIT


async def test_no_network_does_not_use_up_daily_limit() -> None:
    key = SimpleNamespace(host="api-iot.he.services", port=443, ssl=True)
    offline = aiohttp.ClientConnectorError(key, OSError("network down"))  # type: ignore[arg-type]
    client, api, _ = refresher(*[offline] * (maintenance.DAILY_LIMIT + 2))
    for _ in range(maintenance.DAILY_LIMIT + 3):
        await client.refresh(MAC)
        await client.close()  # drop the scheduled retry, call refresh directly
    assert api.calls == maintenance.DAILY_LIMIT + 3
    group = client._appliances[MAC]  # pylint: disable=protected-access
    assert group[0].maintenance == NEW_FILTER


async def test_cycle_end_reads_once_after_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(maintenance, "CYCLE_END_DELAY", 0)
    client, api, hon = refresher()
    client.cycle_finished(MAC)
    client.cycle_finished(MAC)
    client.cycle_finished("11-22-33-44-55-66")
    await asyncio.gather(*client._pending.values())  # pylint: disable=protected-access
    assert api.calls == 1
    assert hon.notified == 1


async def test_periodic_read_spaces_appliances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(maintenance, "REFRESH_INTERVAL", 0)
    gaps: list[tuple[float, float]] = []

    def uniform(low: float, high: float) -> float:
        gaps.append((low, high))
        return 0.0

    monkeypatch.setattr(random, "uniform", uniform)
    api = FakeAPI()
    appliances = [appliance(api, FILTER), appliance(api, FILTER, mac="11-22")]
    client = MaintenanceRefresher(FakeHon(), appliances)  # type: ignore[arg-type]
    client.start()
    for _ in range(5):
        await asyncio.sleep(0)
    await client.close()
    assert [a.maintenance for a in appliances] == [NEW_FILTER, NEW_FILTER]
    # A gap before the second appliance, none before the first
    assert gaps and len(gaps) < api.calls
    assert set(gaps) == {maintenance.APPLIANCE_GAP}


async def test_periodic_read_skips_scheduled_appliance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(maintenance, "REFRESH_INTERVAL", 0)
    api = FakeAPI()
    appliances = [appliance(api, FILTER), appliance(api, FILTER, mac="11-22")]
    client = MaintenanceRefresher(FakeHon(), appliances)  # type: ignore[arg-type]
    client.cycle_finished(MAC)
    client.start()
    for _ in range(5):
        await asyncio.sleep(0)
    await client.close()
    assert [a.maintenance for a in appliances] == [FILTER, NEW_FILTER]


async def test_close_cancels_pending_reads() -> None:
    client, api, _ = refresher()
    client.start()
    client.cycle_finished(MAC)
    await client.close()
    await asyncio.sleep(0)
    assert api.calls == 0
    assert not client._pending  # pylint: disable=protected-access
    assert client._periodic_task is None  # pylint: disable=protected-access


async def test_startup_rate_limit_leaves_no_maintenance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class StartupAPI(FakeAPI):
        async def load_statistics(self, _appliance: HonAppliance) -> dict[str, Any]:
            return {"mostUsedPrograms": []}

    device = appliance(StartupAPI(exceptions.HonRateLimitError("429")), {})
    with caplog.at_level(logging.WARNING):
        await device.load_statistics()
    assert device.maintenance == {}
    assert device.statistics == {"mostUsedPrograms": []}
    assert "maintenance data not read" in caplog.text


DRAWER = {"drawerCleaning": {"tot": 100, "count": 1, "remaining": 99}}
NEW_DRAWER = {"drawerCleaning": {"tot": 100, "count": 0, "remaining": 100}}


class ResetAPI(FakeAPI):  # pylint: disable=too-few-public-methods
    def __init__(self, *answers: Any) -> None:
        super().__init__(*answers)
        self.resets: list[str] = []

    async def reset_maintenance_counter(
        self, _appliance: HonAppliance, counter: str
    ) -> None:
        self.resets.append(counter)


def washer(api: ResetAPI, appliance_type: str = "WD") -> HonAppliance:
    info = {"applianceTypeName": appliance_type, "macAddress": MAC, "nickName": "W"}
    result = HonAppliance(api, info)  # type: ignore[arg-type]
    result.update_maintenance(dict(DRAWER))
    return result


def test_only_known_counters_are_resettable() -> None:
    assert washer(ResetAPI()).resettable_counters == ["drawerCleaning"]
    assert washer(ResetAPI(), "DW").resettable_counters == []


async def test_reset_reads_the_counters_again() -> None:
    api = ResetAPI(NEW_DRAWER)
    device = washer(api)
    await device.reset_maintenance_counter("drawerCleaning")
    assert api.resets == ["drawerCleaning"]
    assert device.maintenance == NEW_DRAWER


@pytest.mark.parametrize("answer", [exceptions.ApiError("down"), {}])
async def test_reset_keeps_the_counters_when_not_read(answer: Any) -> None:
    api = ResetAPI(answer)
    device = washer(api)
    await device.reset_maintenance_counter("drawerCleaning")
    assert api.resets == ["drawerCleaning"]
    assert device.maintenance == DRAWER


@pytest.mark.parametrize("counter", ["drumCleaning", "filterCleaning"])
async def test_reset_refuses_other_counters(counter: str) -> None:
    api = ResetAPI()
    with pytest.raises(ValueError):
        await washer(api).reset_maintenance_counter(counter)
    assert not api.resets
