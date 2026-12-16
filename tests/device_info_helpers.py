"""Read device information without using the deprecated modern mapping API."""

from typing import Any

from homeassistant.helpers.entity import DeviceInfo


def device_info_value(info: DeviceInfo | None, field: str) -> Any:
    """Read an explicitly present field from either supported representation."""
    assert info is not None
    if isinstance(info, dict):
        return info[field]
    return getattr(info, field)


def device_identifiers(info: DeviceInfo | None) -> set[tuple[str, str]]:
    """Return stable device identifiers from either supported representation."""
    return device_info_value(info, "identifiers")
