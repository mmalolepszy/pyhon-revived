import asyncio
import importlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Optional,
    Dict,
    Any,
    TYPE_CHECKING,
    List,
    TypeVar,
    overload,
    Self,
    Tuple,
    Callable,
    Awaitable,
)

from pyhon import diagnose, exceptions, log
from pyhon.appliances.base import ApplianceBase
from pyhon.attributes import HonAttribute
from pyhon.command_loader import HonCommandLoader
from pyhon.commands import HonCommand
from pyhon.parameter.base import HonParameter
from pyhon.parameter.enum import HonParameterEnum
from pyhon.parameter.range import HonParameterRange
from pyhon.troubleshooting import HonError, decode_errors, troubleshooting_entries
from pyhon.typedefs import Parameter

if TYPE_CHECKING:
    from pyhon import HonAPI

_LOGGER = log.get_logger(__name__)

T = TypeVar("T")

# Sends the request which resets a maintenance counter
CounterReset = Callable[["HonAPI", "HonAppliance", str], Awaitable[None]]


def _reset_counter(
    api: "HonAPI", appliance: "HonAppliance", counter: str
) -> Awaitable[None]:
    return api.reset_counter(appliance, counter)


def _reset_filter_cleaning(
    api: "HonAPI", appliance: "HonAppliance", _counter: str
) -> Awaitable[None]:
    return api.reset_filter_cleaning(appliance)


# pylint: disable=too-many-public-methods,too-many-instance-attributes
class HonAppliance:
    _MINIMAL_UPDATE_INTERVAL = 5  # seconds
    # Counters the hOn app lets the user reset by hand, and how: the request
    # depends on the appliance type, not only on the counter.
    # The drum cleaning one is not among them: it takes a drum cleaning cycle.
    _COUNTER_RESETS: Dict[Tuple[str, str], CounterReset] = {
        ("WM", "drawerCleaning"): _reset_counter,
        ("WM", "filterCleaning"): _reset_filter_cleaning,
        ("WD", "drawerCleaning"): _reset_counter,
        ("WD", "filterCleaning"): _reset_filter_cleaning,
    }

    def __init__(
        self, api: Optional["HonAPI"], info: Dict[str, Any], zone: int = 0
    ) -> None:
        if attributes := info.get("attributes"):
            info["attributes"] = {v["parName"]: v["parValue"] for v in attributes}
        self._info: Dict[str, Any] = info
        log.register_appliance(
            self.appliance_type,
            self.mac_address,
            str(info.get("nickName", "")),
            str(info.get("serialNumber", "")),
        )
        self._api: Optional[HonAPI] = api
        self._appliance_model: Dict[str, Any] = {}

        self._commands: Dict[str, HonCommand] = {}
        self._statistics: Dict[str, Any] = {}
        self._maintenance: Dict[str, Any] = {}
        self._maintenance_read_at: Optional[datetime] = None
        self._attributes: Dict[str, Any] = {}
        self._zone: int = zone
        self._additional_data: Dict[str, Any] = {}
        self._last_update: Optional[datetime] = None
        self._default_setting = HonParameter("", {}, "")
        self._connection = (
            not self._attributes.get("lastConnEvent", {}).get("category", "")
            == "DISCONNECTED"
        )
        self._extra: Optional[ApplianceBase] = None

    async def create(self) -> Self:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, HonAppliance.import_module, self)
        return self

    def import_module(self) -> None:
        try:
            self._extra = importlib.import_module(
                f"pyhon.appliances.{self.appliance_type.lower()}"
            ).Appliance(self)
        except ModuleNotFoundError:
            self._extra = None

    def _get_nested_item(self, item: str) -> Any:
        result: List[Any] | Dict[str, Any] = self.data
        for key in item.split("."):
            if all(k in "0123456789" for k in key) and isinstance(result, list):
                result = result[int(key)]
            elif isinstance(result, dict):
                result = result[key]
        return result

    def __getitem__(self, item: str) -> Any:
        if self._zone:
            item += f"Z{self._zone}"
        if "." in item:
            return self._get_nested_item(item)
        if item in self.data:
            return self.data[item]
        if item in self.attributes["parameters"]:
            return self.attributes["parameters"][item].value
        return self.info[item]

    @overload
    def get(self, item: str, default: None = None) -> Any: ...

    @overload
    def get(self, item: str, default: T) -> T: ...

    def get(self, item: str, default: Optional[T] = None) -> Any:
        try:
            return self[item]
        except (KeyError, IndexError):
            return default

    def _check_name_zone(self, name: str, frontend: bool = True) -> str:
        zone = " Z" if frontend else "_z"
        attribute: str = self._info.get(name, "")
        if attribute and self._zone:
            return f"{attribute}{zone}{self._zone}"
        return attribute

    @property
    def connection(self) -> bool:
        return self._connection

    @connection.setter
    def connection(self, connection: bool) -> None:
        self._connection = connection

    @property
    def appliance_model_id(self) -> str:
        return str(self._info.get("applianceModelId", ""))

    @property
    def appliance_type(self) -> str:
        return str(self._info.get("applianceTypeName", ""))

    @property
    def mac_address(self) -> str:
        return str(self.info.get("macAddress", ""))

    @property
    def unique_id(self) -> str:
        default_mac = "xx-xx-xx-xx-xx-xx"
        import_name = f"{self.appliance_type.lower()}_{self.appliance_model_id}"
        result = self._check_name_zone("macAddress", frontend=False)
        result = result.replace(default_mac, import_name)
        return result

    @property
    def model_name(self) -> str:
        return self._check_name_zone("modelName")

    @property
    def brand(self) -> str:
        brand = self._check_name_zone("brand")
        return brand[0].upper() + brand[1:]

    @property
    def nick_name(self) -> str:
        result = self._check_name_zone("nickName")
        if not result or re.findall("^[xX1\\s-]+$", result):
            return self.model_name
        return result

    @property
    def code(self) -> str:
        code: str = self.info.get("code", "")
        if code:
            return code
        serial_number: str = self.info.get("serialNumber", "")
        return serial_number[:8] if len(serial_number) < 18 else serial_number[:11]

    @property
    def model_id(self) -> int:
        return int(self._info.get("applianceModelId", 0))

    @property
    def options(self) -> Dict[str, Any]:
        return dict(self._appliance_model.get("options", {}))

    @property
    def commands(self) -> Dict[str, HonCommand]:
        return self._commands

    @property
    def attributes(self) -> Dict[str, Any]:
        return self._attributes

    @property
    def statistics(self) -> Dict[str, Any]:
        return self._statistics

    @property
    def maintenance(self) -> Dict[str, Any]:
        return self._maintenance

    @property
    def maintenance_read_at(self) -> Optional[datetime]:
        """When the maintenance data was read (UTC); remaining times count from it."""
        return self._maintenance_read_at

    @property
    def resettable_counters(self) -> List[str]:
        """Maintenance counters of this appliance which can be reset."""
        return [
            counter
            for appliance_type, counter in self._COUNTER_RESETS
            if appliance_type == self.appliance_type and counter in self._maintenance
        ]

    async def reset_maintenance_counter(self, counter: str) -> None:
        """Reset a maintenance counter, as the confirm buttons of the hOn app do."""
        if counter not in self.resettable_counters:
            raise ValueError(f"{counter} can't be reset on this appliance")
        await self._COUNTER_RESETS[self.appliance_type, counter](
            self.api, self, counter
        )
        # The result is known, the next regular read confirms it
        values = self._maintenance[counter]
        values = values | {"count": 0, "percentage": 0, "remaining": values["tot"]}
        # Not update_maintenance: the other counters still count from the last read
        self._maintenance = self._maintenance | {counter: values}
        self._statistics |= {counter: values}

    @property
    def info(self) -> Dict[str, Any]:
        return self._info

    @property
    def additional_data(self) -> Dict[str, Any]:
        return self._additional_data

    @property
    def zone(self) -> int:
        return self._zone

    @property
    def api(self) -> "HonAPI":
        """api connection object"""
        if self._api is None:
            raise exceptions.NoAuthenticationException("Missing hOn login")
        return self._api

    async def load_commands(self) -> None:
        command_loader = HonCommandLoader(self.api, self)
        await command_loader.load_commands()
        self._commands = command_loader.commands
        self._additional_data = command_loader.additional_data
        self._appliance_model = command_loader.appliance_data
        self.sync_params_to_command("settings")

    async def load_attributes(self) -> None:
        attributes = await self.api.load_attributes(self)
        for name, values in attributes.pop("shadow", {}).get("parameters", {}).items():
            if name in self._attributes.get("parameters", {}):
                self._attributes["parameters"][name].update(values)
            else:
                self._attributes.setdefault("parameters", {})[name] = HonAttribute(
                    values
                )
        self._attributes |= attributes
        if category := attributes.get("lastConnEvent", {}).get("category"):
            self._connection = category != "DISCONNECTED"
        # Before the derived attributes, which override some values of offline appliances
        self.sync_params_to_command("settings")
        self.refresh_derived_attributes()

    def update_parameters(self, parameters: List[Dict[str, str]]) -> None:
        """Apply parameter changes from an appliance status message. Options can
        come as their applianceModel aliases (opt1, opt2, ...)."""
        options = self.options
        for parameter in parameters:
            name = options.get(parameter["parName"], parameter["parName"])
            attribute = self._attributes.get("parameters", {}).get(name)
            if attribute is not None:
                attribute.update(parameter)
            else:
                _LOGGER.warning(
                    "%s: unknown parameter %s", self.nick_name, parameter["parName"]
                )

    def refresh_derived_attributes(self) -> None:
        if self._extra:
            self._attributes = self._extra.attributes(self._attributes)

    async def load_statistics(self) -> None:
        self._statistics = await self.api.load_statistics(self)
        try:
            self.update_maintenance(await self.api.load_maintenance(self))
        except exceptions.ApiError as error:
            _LOGGER.warning("%s: maintenance data not read: %s", self.nick_name, error)

    def update_maintenance(self, maintenance: Dict[str, Any]) -> None:
        self._maintenance = maintenance
        self._maintenance_read_at = datetime.now(timezone.utc)
        # Also in statistics, where it was before (device info, data archive)
        self._statistics |= maintenance

    @property
    def troubleshooting(self) -> List[Dict[str, Any]]:
        """Troubleshooting entries for this appliance type and brand.

        They come from the list bundled with pyhon (``troubleshooting.json``),
        so no request to the hOn cloud is made.
        """
        return troubleshooting_entries(
            self.appliance_type, str(self.info.get("brand", ""))
        )

    @property
    def errors(self) -> List[HonError]:
        """Active errors decoded from the ``errors`` attribute.

        Empty when the appliance reports no error. Without troubleshooting
        data the codes fall back to ``bit<n>`` for every set bit, so the
        property can always be used to detect an error state.

        The raw text of the attribute is decoded: ``HonAttribute.value`` goes
        through ``str_to_float``, which reads a hex bit field such as ``"3e8"``
        as the float ``300000000.0``.
        """
        raw = self._attributes.get("parameters", {}).get("errors")
        value = str(raw) if isinstance(raw, HonAttribute) else raw
        return decode_errors(value, self.troubleshooting)

    @property
    def error_codes(self) -> List[str]:
        """Display codes of the active errors, e.g. ``["E4"]``."""
        return [error.code for error in self.errors]

    async def update(self, force: bool = False) -> None:
        now = datetime.now()
        min_age = now - timedelta(seconds=self._MINIMAL_UPDATE_INTERVAL)
        if force or not self._last_update or self._last_update < min_age:
            self._last_update = now
            await self.load_attributes()

    @property
    def command_parameters(self) -> Dict[str, Dict[str, str | float]]:
        return {n: c.parameter_value for n, c in self._commands.items()}

    @property
    def settings(self) -> Dict[str, Parameter]:
        result: Dict[str, Parameter] = {}
        for name, command in self._commands.items():
            for key in command.setting_keys:
                setting = command.settings.get(key, self._default_setting)
                result[f"{name}.{key}"] = setting
        if self._extra:
            return self._extra.settings(result)
        return result

    @property
    def available_settings(self) -> List[str]:
        result = []
        for name, command in self._commands.items():
            for key in command.setting_keys:
                result.append(f"{name}.{key}")
        return result

    @property
    def data(self) -> Dict[str, Any]:
        result = {
            "attributes": self.attributes,
            "appliance": self.info,
            "statistics": self.statistics,
            "additional_data": self._additional_data,
            **self.command_parameters,
            **self.attributes,
        }
        return result

    @property
    def diagnose(self) -> str:
        return diagnose.yaml_export(self, anonymous=True)

    async def data_archive(self, path: Path) -> str:
        return await diagnose.zip_archive(self, path, anonymous=True)

    def sync_command_to_params(
        self, command_name: str, params: Dict[str, str | float]
    ) -> None:
        if not (command := self.commands.get(command_name)):
            return
        for key in self.attributes.get("parameters", {}):
            new = command.parameters.get(key)
            if new and key in params:
                self.attributes["parameters"][key].update(
                    str(new.intern_value), shield=True
                )

    def sync_params_to_command(self, command_name: str) -> None:
        if not (command := self.commands.get(command_name)):
            return
        for key, setting in command.settings.items():
            if (
                new := self.attributes.get("parameters", {}).get(key)
            ) is None or new.value == "":
                continue
            try:
                if not isinstance(setting, HonParameterRange):
                    self._set_reported_value(setting, str(new.value))
                else:
                    self._set_reported_range_value(setting, float(new.value))
            except ValueError as error:
                _LOGGER.info("Can't set %s - %s", key, error)
                continue

    @classmethod
    def _set_reported_range_value(
        cls, setting: HonParameterRange, value: float
    ) -> None:
        """Round to the nearest step: a wine cellar reports whole °F, so a
        target of 8 °C comes back as 7.8, which a step of 1 rejects."""
        try:
            setting.value = cls._round_to_step(setting, value)
        except ValueError:
            # The limits come from the last program started by pyhon
            setting.reset_allowed_values()
            setting.value = cls._round_to_step(setting, value)

    @staticmethod
    def _round_to_step(setting: HonParameterRange, value: float) -> float:
        steps = round((value - setting.min) / setting.step)
        return round(setting.min + steps * setting.step, 2)

    @staticmethod
    def _set_reported_value(setting: Parameter, value: str | float) -> None:
        try:
            setting.value = value
        except ValueError:
            # The limits come from the last program started by pyhon
            setting.reset_allowed_values()
            setting.value = value

    def sync_command(
        self,
        main: str,
        target: Optional[List[str] | str] = None,
        to_sync: Optional[List[str] | bool] = None,
    ) -> None:
        base: Optional[HonCommand] = self.commands.get(main)
        if not base:
            return
        for command, data in self.commands.items():
            if command == main or target and command not in target:
                continue

            for name, target_param in data.parameters.items():
                if not (base_param := base.parameters.get(name)):
                    continue
                if to_sync and (
                    (isinstance(to_sync, list) and name not in to_sync)
                    or not base_param.mandatory
                ):
                    continue
                self.sync_parameter(base_param, target_param)

    def sync_parameter(self, main: Parameter, target: Parameter) -> None:
        if not main.has_value:
            return
        if isinstance(main, HonParameterRange) and isinstance(
            target, HonParameterRange
        ):
            target.max = main.max
            target.min = main.min
            target.step = main.step
        elif isinstance(target, HonParameterRange):
            target.max = int(main.value)
            target.min = int(main.value)
            target.step = 1
        elif isinstance(target, HonParameterEnum):
            target.values = main.values
        target.value = main.value
