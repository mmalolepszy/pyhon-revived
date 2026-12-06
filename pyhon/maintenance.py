"""Refresh of maintenance data (/commands/v1/maintenance-cycle).

The hOn cloud does not send maintenance counters (cleaning cycles, tablets,
filters, last check-up) over MQTT, so they are read again after a finished
cycle and every 12 hours. Only this small endpoint is polled, and rarely:
frequent REST polling led to Haier's takedown request in 2024.
"""

import asyncio
import random
import time
from collections import deque
from typing import TYPE_CHECKING, Dict, List, Optional

import aiohttp

from pyhon import exceptions, log
from pyhon.appliance import HonAppliance

if TYPE_CHECKING:
    from pyhon import Hon

_LOGGER = log.get_logger(__name__)

REFRESH_INTERVAL = 12 * 3600  # seconds
# Give the cloud time to count the finished cycle
CYCLE_END_DELAY = 5 * 60
# Reads per appliance in 24 hours, in case machMode keeps flapping. Only
# requests that reached the cloud count.
DAILY_LIMIT = 8
RETRY_DELAY = 5 * 60  # first retry after a failed read, then doubled
APPLIANCE_GAP = (1.0, 5.0)  # seconds between appliances in a periodic read
_DAY = 24 * 3600


class MaintenanceRefresher:
    def __init__(self, hon: "Hon", appliances: List[HonAppliance]) -> None:
        self._hon = hon
        self._appliances = self._with_maintenance(appliances)
        self._reads: Dict[str, deque[float]] = {}
        self._failures: Dict[str, int] = {}
        self._pending: Dict[str, asyncio.Task[None]] = {}
        self._periodic_task: Optional[asyncio.Task[None]] = None
        self._paused_until = 0.0

    @staticmethod
    def _with_maintenance(
        appliances: List[HonAppliance],
    ) -> Dict[str, List[HonAppliance]]:
        """Appliances that returned maintenance data at startup, by MAC address.

        The zone copies of a multi-zone appliance share its MAC address, so one
        read serves all of them.
        """
        result: Dict[str, List[HonAppliance]] = {}
        for appliance in appliances:
            result.setdefault(appliance.mac_address, []).append(appliance)
        return {
            mac: group
            for mac, group in result.items()
            if any(appliance.maintenance for appliance in group)
        }

    def start(self) -> None:
        if self._appliances and not self._periodic_task:
            self._periodic_task = asyncio.create_task(self._periodic())

    async def _periodic(self) -> None:
        # The startup read is the first one
        while True:
            await asyncio.sleep(REFRESH_INTERVAL)
            # A scheduled read (after a cycle, or a retry) will come anyway
            due = [mac for mac in self._appliances if mac not in self._pending]
            for number, mac in enumerate(due):
                if number:
                    # Not all appliances of an account at once
                    await asyncio.sleep(random.uniform(*APPLIANCE_GAP))
                await self.refresh(mac)

    def cycle_finished(self, mac: str) -> None:
        """Read the counters again shortly after a finished cycle."""
        self._schedule(mac, CYCLE_END_DELAY)

    def _schedule(self, mac: str, delay: float) -> None:
        if mac not in self._appliances or mac in self._pending:
            return
        self._pending[mac] = asyncio.create_task(self._delayed_refresh(mac, delay))

    async def _delayed_refresh(self, mac: str, delay: float) -> None:
        await asyncio.sleep(delay)
        del self._pending[mac]
        await self.refresh(mac)

    def _allowed(self, mac: str) -> bool:
        now = time.monotonic()
        if now < self._paused_until:
            return False
        reads = self._reads.setdefault(mac, deque())
        while reads and reads[0] <= now - _DAY:
            reads.popleft()
        if len(reads) >= DAILY_LIMIT:
            _LOGGER.warning(
                "Maintenance data of %s: %d reads in 24 h, skipping this one",
                self._appliances[mac][0].nick_name,
                DAILY_LIMIT,
            )
            return False
        return True

    def _retry(self, mac: str, name: str, error: Exception) -> None:
        failures = self._failures.get(mac, 0)
        self._failures[mac] = failures + 1
        delay = min(RETRY_DELAY * 2**failures, REFRESH_INTERVAL)
        _LOGGER.warning(
            "Maintenance data of %s not read (%r), retry in %d min",
            name,
            error,
            delay // 60,
        )
        self._schedule(mac, delay)

    async def refresh(self, mac: str) -> None:
        if not (group := self._appliances.get(mac)) or not self._allowed(mac):
            return
        try:
            maintenance = await group[0].api.load_maintenance(group[0])
        except aiohttp.ClientConnectorError as error:
            # No connection (network down, DNS): the request never reached the
            # cloud, so it does not count towards the daily limit
            self._retry(mac, group[0].nick_name, error)
            return
        except exceptions.HonRateLimitError:
            self._reads[mac].append(time.monotonic())
            _LOGGER.warning("Maintenance data: too many requests, pausing reads")
            self._paused_until = time.monotonic() + REFRESH_INTERVAL
            return
        except Exception as error:  # pylint: disable=broad-exception-caught
            self._reads[mac].append(time.monotonic())
            self._retry(mac, group[0].nick_name, error)
            return
        self._reads[mac].append(time.monotonic())
        if not maintenance:
            empty = exceptions.ApiError("Empty maintenance data")
            self._retry(mac, group[0].nick_name, empty)
            return
        self._failures.pop(mac, None)
        for appliance in group:
            appliance.update_maintenance(maintenance)
        self._hon.notify()

    async def close(self) -> None:
        tasks = list(self._pending.values())
        if self._periodic_task:
            tasks.append(self._periodic_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._periodic_task = None
