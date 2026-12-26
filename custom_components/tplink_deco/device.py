"""TP-Link Deco."""

from collections.abc import Mapping

from homeassistant.helpers import device_registry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_DECO_POSTFIX
from .const import CONF_DECO_PREFIX
from .const import DEFAULT_DECO_POSTFIX
from .const import DOMAIN
from .coordinator import TpLinkDeco


def generate_name(name: str, prefix: str, postfix: str) -> str:
    """Format a Deco or client name with optional prefix and postfix."""
    parts = [name]
    if prefix:
        parts.insert(0, prefix)
    if postfix:
        parts.append(postfix)
    return " ".join(parts)


def _get_deco_affixes(
    coordinator: DataUpdateCoordinator | None,
) -> tuple[str, str]:
    """Return configured Deco prefix and postfix, falling back to defaults."""
    config_entry = getattr(coordinator, "config_entry", None)
    data = getattr(config_entry, "data", None)
    if not isinstance(data, Mapping):
        return "", DEFAULT_DECO_POSTFIX
    return (
        data.get(CONF_DECO_PREFIX, ""),
        data.get(CONF_DECO_POSTFIX, DEFAULT_DECO_POSTFIX),
    )


def create_device_info(
    deco: TpLinkDeco,
    master_deco: TpLinkDeco,
    coordinator: DataUpdateCoordinator | None = None,
) -> DeviceInfo:
    """Return device info."""
    if deco is None:
        return None
    deco_prefix, deco_postfix = _get_deco_affixes(coordinator)
    device_info = DeviceInfo(
        identifiers={(DOMAIN, deco.mac)},
        name=generate_name(deco.name or deco.mac, deco_prefix, deco_postfix),
        manufacturer="TP-Link Deco",
        model=deco.device_model,
        sw_version=deco.sw_version,
        hw_version=deco.hw_version,
    )
    if master_deco is not None and deco != master_deco:
        if not hasattr(device_registry, "async_get_device_id_by_identifier"):
            # Compatibility with Home Assistant versions before via_device_id.
            device_info["via_device"] = (DOMAIN, master_deco.mac)
        elif coordinator is not None:
            master_device_id = (
                device_registry.async_get(coordinator.hass)
                .async_get_or_create(
                    config_entry_id=coordinator.config_entry.entry_id,
                    identifiers={(DOMAIN, master_deco.mac)},
                    name=generate_name(
                        master_deco.name or master_deco.mac,
                        deco_prefix,
                        deco_postfix,
                    ),
                    manufacturer="TP-Link Deco",
                    model=master_deco.device_model,
                    sw_version=master_deco.sw_version,
                    hw_version=master_deco.hw_version,
                )
                .id
            )
            device_info["via_device_id"] = master_device_id

    return device_info
