"""Tests for the device info of a Deco."""

from types import SimpleNamespace

import pytest

from custom_components.tplink_deco import device
from custom_components.tplink_deco.const import DOMAIN
from custom_components.tplink_deco.coordinator import TpLinkDeco

MASTER = TpLinkDeco("AA:BB:CC:DD:EE:01")
SATELLITE = TpLinkDeco("AA:BB:CC:DD:EE:02")
COORDINATOR = SimpleNamespace(
    hass=None, config_entry=SimpleNamespace(entry_id="entry-id")
)


def values(info):
    """The fields that are set: DeviceInfo is a dict before it became a dataclass."""
    if isinstance(info, dict):
        return dict(info)
    fields = ("identifiers", "name", "via_device", "via_device_id")
    known = {name: getattr(info, name) for name in fields}
    return {k: v for k, v in known.items() if isinstance(v, (set, str, tuple))}


@pytest.fixture
def registry(monkeypatch):
    """Device registry of a Home Assistant version with via_device_id."""
    calls = []

    def get_or_create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="master-id")

    fake = SimpleNamespace(
        async_get=lambda hass: SimpleNamespace(async_get_or_create=get_or_create),
        async_get_device_id_by_identifier=None,
    )
    monkeypatch.setattr(device, "device_registry", fake)
    return calls


def test_satellite_is_linked_to_master_by_id(registry, caplog):
    device_info = device.create_device_info(SATELLITE, MASTER, COORDINATOR)

    assert "deprecated" not in caplog.text
    info = values(device_info)
    assert info["via_device_id"] == "master-id"
    assert info["identifiers"] == {(DOMAIN, SATELLITE.mac)}
    assert registry[0]["identifiers"] == {(DOMAIN, MASTER.mac)}
    assert "via_device" not in info


def test_satellite_is_linked_by_identifier_before_via_device_id(monkeypatch):
    monkeypatch.setattr(device, "device_registry", SimpleNamespace())

    info = values(device.create_device_info(SATELLITE, MASTER, COORDINATOR))

    assert info["via_device"] == (DOMAIN, MASTER.mac)
    assert "via_device_id" not in info


def test_master_has_no_via(registry):
    info = values(device.create_device_info(MASTER, MASTER, COORDINATOR))

    assert "via_device_id" not in info
    assert "via_device" not in info
    assert registry == []
