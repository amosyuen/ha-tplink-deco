"""TP-Link Deco."""

from dataclasses import dataclass
import logging
from typing import Any
from typing import Callable

from homeassistant.components.sensor import SensorEntity
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.components.sensor.const import SensorDeviceClass
from homeassistant.components.sensor.const import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.const import UnitOfDataRate
from homeassistant.const import UnitOfInformation
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import COORDINATOR_CLIENTS_KEY
from .const import COORDINATOR_DECOS_KEY
from .const import COORDINATOR_MOBILE_KEY
from .const import DOMAIN
from .const import SIGNAL_DECO_ADDED
from .coordinator import TpLinkDeco
from .coordinator import TplinkDecoClientUpdateCoordinator
from .coordinator import TplinkDecoUpdateCoordinator
from .device import create_device_info
from .mobile import TplinkDecoMobileDataUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)


def backhaul_type(connection_type: Any) -> Any:
    """Backhaul type for the sensor: every band the firmware reports, in order."""
    if isinstance(connection_type, list):
        bands = [band for band in connection_type if isinstance(band, str) and band]
        return ", ".join(bands) if bands else None
    return connection_type


@dataclass(frozen=True, kw_only=True)
class TplinkDecoDiagnosticSensorDescription(SensorEntityDescription):
    """Description of a TP-Link Deco diagnostic sensor."""

    value_fn: Callable[[TpLinkDeco], Any]


@dataclass(frozen=True, kw_only=True)
class TplinkCoordinatorHealthSensorDescription(SensorEntityDescription):
    """Description of a coordinator health sensor."""

    coordinator_key: str
    value_fn: Callable[[Any], Any]


DIAGNOSTIC_SENSOR_DESCRIPTIONS: tuple[TplinkDecoDiagnosticSensorDescription, ...] = (
    TplinkDecoDiagnosticSensorDescription(
        key="ip_address",
        name="IP address",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda deco: deco.ip_address,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="bssid_2_4ghz",
        name="BSSID 2.4 GHz",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda deco: deco.bssid_band2_4,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="bssid_5ghz",
        name="BSSID 5 GHz",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda deco: deco.bssid_band5,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="connection_type",
        name="Backhaul type",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda deco: backhaul_type(deco.connection_type),
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="backhaul_speed",
        name="Backhaul speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        value_fn=lambda deco: deco.backhaul_speed,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="backhaul_max_speed",
        name="Backhaul max speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        value_fn=lambda deco: deco.backhaul_max_speed,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="cpu_usage",
        name="CPU usage",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda deco: deco.cpu_usage,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="cpu_usage_raw",
        name="CPU usage raw",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda deco: deco.cpu_usage_raw,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="mem_usage",
        name="Memory usage",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda deco: deco.mem_usage,
    ),
    TplinkDecoDiagnosticSensorDescription(
        key="mem_usage_raw",
        name="Memory usage raw",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda deco: deco.mem_usage_raw,
    ),
)


COORDINATOR_HEALTH_SENSOR_DESCRIPTIONS: tuple[
    TplinkCoordinatorHealthSensorDescription, ...
] = (
    TplinkCoordinatorHealthSensorDescription(
        key="deco_last_successful_update",
        name="Deco last successful update",
        coordinator_key=COORDINATOR_DECOS_KEY,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.health.last_successful_update,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="deco_response_time",
        name="Deco API response time",
        coordinator_key=COORDINATOR_DECOS_KEY,
        device_class=SensorDeviceClass.DURATION,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: coordinator.health.response_time_ms,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="deco_last_error",
        name="Deco last error",
        coordinator_key=COORDINATOR_DECOS_KEY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.health.last_error,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="client_last_successful_update",
        name="Client last successful update",
        coordinator_key=COORDINATOR_CLIENTS_KEY,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.health.last_successful_update,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="client_response_time",
        name="Client API response time",
        coordinator_key=COORDINATOR_CLIENTS_KEY,
        device_class=SensorDeviceClass.DURATION,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: coordinator.health.response_time_ms,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="client_timeout_count",
        name="Client timeouts",
        coordinator_key=COORDINATOR_CLIENTS_KEY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.health.timeout_count,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="client_query_mode",
        name="Client query mode",
        coordinator_key=COORDINATOR_CLIENTS_KEY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.client_query_mode,
    ),
    TplinkCoordinatorHealthSensorDescription(
        key="client_last_error",
        name="Client last error",
        coordinator_key=COORDINATOR_CLIENTS_KEY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.health.last_error,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
):
    """Setup sensor platform."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator_decos = data[COORDINATOR_DECOS_KEY]
    coordinator_clients = data[COORDINATOR_CLIENTS_KEY]
    coordinator_mobile = data[COORDINATOR_MOBILE_KEY]

    def add_sensors_for_deco(
        deco: TpLinkDeco | None,
    ):
        name_prefix = "Total" if deco is None else deco.name
        unique_id_prefix = (
            f"{coordinator_decos.data.master_deco.mac}_total"
            if deco is None
            else deco.mac
        )

        entities = [
            TplinkTotalClientDataRateSensor(
                coordinator_decos,
                coordinator_clients,
                f"{name_prefix} Down",
                f"{unique_id_prefix}_down",
                "down_kilobytes_per_s",
                deco,
            ),
            TplinkTotalClientDataRateSensor(
                coordinator_decos,
                coordinator_clients,
                f"{name_prefix} Up",
                f"{unique_id_prefix}_up",
                "up_kilobytes_per_s",
                deco,
            ),
        ]

        if deco is not None:
            for description in DIAGNOSTIC_SENSOR_DESCRIPTIONS:
                value = description.value_fn(deco)

                if value is None or value == "" or value == []:
                    continue

                entities.append(
                    TplinkDecoDiagnosticSensor(
                        coordinator_decos,
                        deco.mac,
                        description,
                    )
                )

        async_add_entities(entities)

    tracked_decos = set()
    client_count_tracked_decos = set()
    total_added = False

    @callback
    def add_untracked_deco_sensors():
        """Add new tracker entities for decos (and the total sensors)."""
        nonlocal total_added

        # The "Total" sensors need the master Deco for their unique id / device.
        # It may not be known on the first refresh (e.g. a satellite-only entry),
        # so (re)try adding them whenever decos are discovered.
        if not total_added and coordinator_decos.data.master_deco is not None:
            add_sensors_for_deco(None)  # Total sensors
            master_deco = coordinator_decos.data.master_deco
            async_add_entities(
                TplinkCoordinatorHealthSensor(
                    coordinator_decos,
                    data[description.coordinator_key],
                    master_deco.mac,
                    description,
                )
                for description in COORDINATOR_HEALTH_SENSOR_DESCRIPTIONS
            )
            total_added = True

        for mac, deco in coordinator_decos.data.decos.items():
            if mac in tracked_decos:
                continue

            _LOGGER.debug(
                "add_untracked_deco_sensors: Adding deco sensors for mac=%s", deco.mac
            )
            add_sensors_for_deco(deco)
            tracked_decos.add(mac)

    add_untracked_deco_sensors()

    @callback
    def add_untracked_client_count_sensors():
        """Add client count sensors after the first successful client refresh."""
        if not coordinator_clients.has_successful_refresh:
            return

        entities = []
        for mac in coordinator_decos.data.decos:
            if mac in client_count_tracked_decos:
                continue

            entities.append(
                TplinkDecoClientCountSensor(
                    coordinator_decos,
                    coordinator_clients,
                    mac,
                )
            )
            client_count_tracked_decos.add(mac)

        if entities:
            async_add_entities(entities)

    coordinator_clients.on_close(
        coordinator_clients.async_add_listener(add_untracked_client_count_sensors)
    )
    add_untracked_client_count_sensors()

    coordinator_decos.on_close(
        async_dispatcher_connect(hass, SIGNAL_DECO_ADDED, add_untracked_deco_sensors)
    )

    mobile_data_sensor_added = False

    @callback
    def add_mobile_data_usage_sensor() -> None:
        """Add the optional mobile usage sensor after feature detection."""
        nonlocal mobile_data_sensor_added
        master_deco = coordinator_decos.data.master_deco
        if (
            mobile_data_sensor_added
            or coordinator_mobile.data is None
            or master_deco is None
        ):
            return

        async_add_entities(
            [
                TplinkMobileDataUsageSensor(
                    coordinator_decos,
                    coordinator_mobile,
                    master_deco.mac,
                )
            ]
        )
        mobile_data_sensor_added = True

    entry.async_on_unload(
        coordinator_mobile.async_add_listener(add_mobile_data_usage_sensor)
    )
    add_mobile_data_usage_sensor()


class TplinkTotalClientDataRateSensor(CoordinatorEntity, SensorEntity):
    """TP-Link total client data rate sensor entity."""

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        coordinator_clients: TplinkDecoClientUpdateCoordinator,
        name: str,
        unique_id: str,
        client_attribute: str,
        deco: TpLinkDeco | None,
    ) -> None:
        self._coordinator_decos = coordinator_decos
        self._client_attribute = client_attribute
        self._deco = deco

        self._attr_device_class = SensorDeviceClass.DATA_RATE
        self._attr_name = name
        self._attr_native_unit_of_measurement = UnitOfDataRate.KILOBYTES_PER_SECOND
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_unique_id = unique_id
        super().__init__(coordinator_clients)
        self._update_state()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        master_deco = self._coordinator_decos.data.master_deco
        return create_device_info(
            self._deco or master_deco, master_deco, self._coordinator_decos
        )

    @callback
    async def async_on_demand_update(self):
        """Request update from coordinator."""
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        """Handle updated data from the coordinator."""
        state = 0.0
        for client in self.coordinator.data.values():
            if client.online and (
                self._deco is None or client.deco_mac == self._deco.mac
            ):
                state += getattr(client, self._client_attribute)
        self._attr_native_value = state


class TplinkMobileDataUsageSensor(CoordinatorEntity, SensorEntity):
    """Monthly mobile data usage reported by supported Deco firmware."""

    _attr_has_entity_name = True
    _attr_name = "Mobile data usage"
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_native_unit_of_measurement = UnitOfInformation.KIBIBYTES
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        coordinator_mobile: TplinkDecoMobileDataUpdateCoordinator,
        master_deco_mac: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator_mobile)
        self._coordinator_decos = coordinator_decos
        self._master_deco_mac = master_deco_mac
        self._attr_unique_id = f"{master_deco_mac}_mobile_data_usage"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach the sensor to the master Deco."""
        master_deco = self._coordinator_decos.data.decos[self._master_deco_mac]
        return create_device_info(master_deco, master_deco, self._coordinator_decos)

    @property
    def native_value(self) -> int | None:
        """Return the monthly usage in KiB."""
        return self.coordinator.data


class TplinkDecoClientCountSensor(CoordinatorEntity, SensorEntity):
    """TP-Link Deco connected client count sensor."""

    _attr_has_entity_name = True
    _attr_name = "Connected clients"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        coordinator_clients: TplinkDecoClientUpdateCoordinator,
        deco_mac: str,
    ) -> None:
        self._coordinator_decos = coordinator_decos
        self._deco_mac = deco_mac
        self._attr_unique_id = f"{deco_mac}_client_count"
        super().__init__(coordinator_clients)
        self._update_state()

    async def async_added_to_hass(self) -> None:
        """Update state after the coordinator listener is registered."""
        await super().async_added_to_hass()
        self._update_state()

    @property
    def _deco(self) -> TpLinkDeco:
        """Return current deco object."""
        return self._coordinator_decos.data.decos[self._deco_mac]

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return create_device_info(
            self._deco,
            self._coordinator_decos.data.master_deco,
            self._coordinator_decos,
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        """Update sensor state."""
        count = 0
        for client in self.coordinator.data.values():
            if client.deco_mac == self._deco_mac and client.online:
                count += 1
        self._attr_native_value = count


class TplinkDecoDiagnosticSensor(CoordinatorEntity, SensorEntity):
    """TP-Link Deco diagnostic sensor entity."""

    entity_description: TplinkDecoDiagnosticSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        deco_mac: str,
        description: TplinkDecoDiagnosticSensorDescription,
    ) -> None:
        super().__init__(coordinator_decos)
        self._deco_mac = deco_mac
        self.entity_description = description
        self._attr_unique_id = f"{deco_mac}_{description.key}"
        self._attr_has_entity_name = True

    @property
    def _deco(self) -> TpLinkDeco:
        """Return current deco object."""
        return self.coordinator.data.decos[self._deco_mac]

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return create_device_info(
            self._deco, self.coordinator.data.master_deco, self.coordinator
        )

    @property
    def native_value(self):
        value = self.entity_description.value_fn(self._deco)
        if value is None or value == "" or value == []:
            return None
        return value


class TplinkCoordinatorHealthSensor(CoordinatorEntity, SensorEntity):
    """TP-Link Deco coordinator health sensor entity."""

    entity_description: TplinkCoordinatorHealthSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        coordinator,
        master_deco_mac: str,
        description: TplinkCoordinatorHealthSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self._coordinator_decos = coordinator_decos
        self._master_deco_mac = master_deco_mac
        self.entity_description = description
        self._attr_unique_id = f"{master_deco_mac}_{description.key}"

    @property
    def available(self) -> bool:
        """Keep health diagnostics available when an update fails."""
        return True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for the master Deco."""
        master_deco = self._coordinator_decos.data.decos[self._master_deco_mac]
        return create_device_info(master_deco, master_deco, self._coordinator_decos)

    @property
    def native_value(self):
        """Return the current coordinator health value."""
        return self.entity_description.value_fn(self.coordinator)
