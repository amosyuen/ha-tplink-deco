"""Tests for Deco device info naming with prefix and postfix settings."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

from custom_components.tplink_deco.binary_sensor import (
    TplinkDecoInternetOnlineBinarySensor,
)
from custom_components.tplink_deco.binary_sensor import TplinkDecoOnlineBinarySensor
from custom_components.tplink_deco.binary_sensor import TplinkDecoWirelessBinarySensor
from custom_components.tplink_deco.button import DecoRefreshStatusButton
from custom_components.tplink_deco.const import CONF_DECO_POSTFIX
from custom_components.tplink_deco.const import CONF_DECO_PREFIX
from custom_components.tplink_deco.const import DEFAULT_DECO_POSTFIX
from custom_components.tplink_deco.const import DOMAIN
from custom_components.tplink_deco.coordinator import TpLinkDeco
from custom_components.tplink_deco.coordinator import TpLinkDecoClient
from custom_components.tplink_deco.coordinator import TpLinkDecoData
from custom_components.tplink_deco.device import create_device_info
from custom_components.tplink_deco.device_tracker import TplinkDecoClientDeviceTracker
from custom_components.tplink_deco.device_tracker import TplinkDecoDeviceTracker
from custom_components.tplink_deco.select import DecoPollingIntervalSelect
from custom_components.tplink_deco.sensor import COORDINATOR_HEALTH_SENSOR_DESCRIPTIONS
from custom_components.tplink_deco.sensor import DIAGNOSTIC_SENSOR_DESCRIPTIONS
from custom_components.tplink_deco.sensor import TplinkCoordinatorHealthSensor
from custom_components.tplink_deco.sensor import TplinkDecoClientCountSensor
from custom_components.tplink_deco.sensor import TplinkDecoDiagnosticSensor
from custom_components.tplink_deco.sensor import TplinkMobileDataUsageSensor
from custom_components.tplink_deco.sensor import TplinkTotalClientDataRateSensor
from custom_components.tplink_deco.switch import DecoPollingSwitch
from custom_components.tplink_deco.wireless import WIRELESS_NETWORKS

MASTER_MAC = "AA:BB:CC:DD:EE:01"
SATELLITE_MAC = "AA:BB:CC:DD:EE:02"
CLIENT_MAC = "11:22:33:44:55:66"


def _deco(mac: str, nickname: str, *, master: bool = False) -> TpLinkDeco:
    deco = TpLinkDeco(mac)
    deco.update(
        {
            "nickname": nickname,
            "role": "master" if master else "slave",
            "device_model": "M4R",
            "hardware_ver": "2.0",
            "software_ver": "1.6.1",
        }
    )
    return deco


def _coordinator(
    data: dict,
    *,
    master: TpLinkDeco | None = None,
    satellite: TpLinkDeco | None = None,
):
    decos = {}
    if master is not None:
        decos[master.mac] = master
    if satellite is not None:
        decos[satellite.mac] = satellite
    return SimpleNamespace(
        hass=MagicMock(),
        config_entry=SimpleNamespace(entry_id="entry-1", data=data),
        data=TpLinkDecoData(master_deco=master, decos=decos),
    )


def test_create_device_info_uses_configured_prefix_and_postfix():
    """Apply configured Deco prefix/postfix to both device info and master registry call."""
    master = _deco(MASTER_MAC, "living_room", master=True)
    satellite = _deco(SATELLITE_MAC, "bedroom")
    coordinator = _coordinator(
        {CONF_DECO_PREFIX: "Deco", CONF_DECO_POSTFIX: ""},
        master=master,
        satellite=satellite,
    )
    registry = MagicMock()
    registry.async_get_or_create.return_value = SimpleNamespace(id="master-device-id")

    with (
        patch(
            "custom_components.tplink_deco.device.device_registry.async_get",
            return_value=registry,
        ),
        patch(
            "custom_components.tplink_deco.device.device_registry.async_get_device_id_by_identifier",
            create=True,
        ),
    ):
        device_info = create_device_info(satellite, master, coordinator)

    assert device_info["identifiers"] == {(DOMAIN, SATELLITE_MAC)}
    assert device_info["name"] == "Deco Bedroom"
    assert device_info["via_device_id"] == "master-device-id"
    assert "name_by_user" not in device_info

    registry.async_get_or_create.assert_called_once()
    kwargs = registry.async_get_or_create.call_args.kwargs
    assert kwargs["identifiers"] == {(DOMAIN, MASTER_MAC)}
    assert kwargs["name"] == "Deco Living Room"
    assert "name_by_user" not in kwargs


def test_create_device_info_empty_prefix_and_postfix():
    """Return bare Deco name when both prefix and postfix are empty."""
    master = _deco(MASTER_MAC, "living_room", master=True)
    coordinator = _coordinator(
        {CONF_DECO_PREFIX: "", CONF_DECO_POSTFIX: ""},
        master=master,
    )

    device_info = create_device_info(master, master, coordinator)

    assert device_info["name"] == "Living Room"
    assert device_info["identifiers"] == {(DOMAIN, MASTER_MAC)}


def test_create_device_info_defaults_when_keys_missing_or_coordinator_absent():
    """Preserve default Deco postfix when keys or coordinator are absent."""
    master = _deco(MASTER_MAC, "living_room", master=True)

    legacy_coordinator = _coordinator({}, master=master)
    default_coordinator = _coordinator(
        {CONF_DECO_PREFIX: "", CONF_DECO_POSTFIX: DEFAULT_DECO_POSTFIX},
        master=master,
    )

    assert create_device_info(master, master, legacy_coordinator)["name"] == (
        "Living Room Deco"
    )
    assert create_device_info(master, master, default_coordinator)["name"] == (
        "Living Room Deco"
    )
    assert create_device_info(master, master)["name"] == "Living Room Deco"


def test_all_platforms_use_configured_deco_device_name():
    """Ensure every platform entity returns the same configured Deco device name."""
    master = _deco(MASTER_MAC, "living_room", master=True)
    config_data = {CONF_DECO_PREFIX: "Deco", CONF_DECO_POSTFIX: ""}
    deco_coordinator = _coordinator(config_data, master=master)
    clients_coordinator = SimpleNamespace(data={})
    mobile_coordinator = SimpleNamespace(data=0)
    wireless_coordinator = SimpleNamespace(
        hass=deco_coordinator.hass,
        config_entry=deco_coordinator.config_entry,
        data={"guest": True},
        ssids={},
    )

    entities = [
        TplinkDecoDeviceTracker(deco_coordinator, master, "Deco", ""),
        TplinkDecoInternetOnlineBinarySensor(deco_coordinator, master.mac),
        TplinkDecoOnlineBinarySensor(deco_coordinator, master.mac),
        TplinkDecoWirelessBinarySensor(
            wireless_coordinator, master, WIRELESS_NETWORKS[1]
        ),
        TplinkTotalClientDataRateSensor(
            deco_coordinator,
            clients_coordinator,
            "Living Room Down",
            f"{master.mac}_down",
            "down_kilobytes_per_s",
            master,
        ),
        TplinkMobileDataUsageSensor(deco_coordinator, mobile_coordinator, master.mac),
        TplinkDecoClientCountSensor(deco_coordinator, clients_coordinator, master.mac),
        TplinkDecoDiagnosticSensor(
            deco_coordinator, master.mac, DIAGNOSTIC_SENSOR_DESCRIPTIONS[0]
        ),
        TplinkCoordinatorHealthSensor(
            deco_coordinator,
            deco_coordinator,
            master.mac,
            COORDINATOR_HEALTH_SENSOR_DESCRIPTIONS[0],
        ),
        DecoPollingSwitch(deco_coordinator),
        DecoRefreshStatusButton(deco_coordinator),
        DecoPollingIntervalSelect(
            deco_coordinator.hass, deco_coordinator.config_entry, deco_coordinator
        ),
    ]

    for entity in entities:
        info = entity.device_info
        assert info["name"] == "Deco Living Room", type(entity).__name__
        assert info["identifiers"] == {(DOMAIN, MASTER_MAC)}, type(entity).__name__


def test_client_tracker_keeps_client_hostname_independent_of_deco_affixes():
    """Keep client device naming controlled by client affixes, not Deco affixes."""
    master = _deco(MASTER_MAC, "living_room", master=True)
    deco_coordinator = _coordinator(
        {CONF_DECO_PREFIX: "Deco", CONF_DECO_POSTFIX: ""},
        master=master,
    )
    client = TpLinkDecoClient(CLIENT_MAC)
    client.name = "Laptop"
    client.deco_mac = MASTER_MAC
    client.online = True

    tracker = TplinkDecoClientDeviceTracker(
        deco_coordinator,
        SimpleNamespace(data={CLIENT_MAC: client}),
        client,
        client_prefix="",
        client_postfix="Client",
        link_client_devices=True,
    )

    assert tracker.hostname == "Laptop Client"
    assert tracker.unique_id == CLIENT_MAC
    assert tracker.device_info["name"] == "Deco Living Room"
