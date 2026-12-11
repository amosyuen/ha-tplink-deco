"""TP-Link Deco Coordinator"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
import ipaddress
import logging
from time import monotonic
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import TplinkDecoApi
from .api import normalize_name
from .client_nodes import LAST_KNOWN
from .client_nodes import assign as assign_client_nodes
from .const import DOMAIN
from .const import SIGNAL_CLIENT_ADDED
from .const import SIGNAL_DECO_ADDED
from .exceptions import LoginForbiddenException
from .exceptions import LoginInvalidException
from .exceptions import TimeoutException
from .exceptions import TransientConnectionException

_LOGGER: logging.Logger = logging.getLogger(__name__)
GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS = 300
CLIENT_BACKOFF_INITIAL_SECONDS = 30
CLIENT_BACKOFF_MAX_SECONDS = 300


@dataclass
class CoordinatorHealth:
    """Runtime health details for a coordinator."""

    last_successful_update: datetime | None = None
    response_time_ms: int | None = None
    timeout_count: int = 0
    consecutive_failures: int = 0
    last_error: str = "0"

    def record_success(self, started: float) -> None:
        """Record a successful coordinator update."""
        self.last_successful_update = dt_util.utcnow()
        self.response_time_ms = round((monotonic() - started) * 1000)
        self.consecutive_failures = 0

    def record_failure(self, started: float, err: Exception) -> None:
        """Record a failed coordinator update without exposing response data."""
        self.response_time_ms = round((monotonic() - started) * 1000)
        self.consecutive_failures += 1
        self.last_error = type(err).__name__
        if isinstance(err, TimeoutException):
            self.timeout_count += 1

    def record_backoff(self, started: float, err: Exception | None = None) -> None:
        """Record coordinator backoff without marking update as successful."""
        self.response_time_ms = round((monotonic() - started) * 1000)
        self.consecutive_failures += 1
        if err is not None:
            self.last_error = type(err).__name__


def coerce_float(value):
    """Coerce numeric values returned as strings by legacy firmware."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def bytes_to_bits(bytes_count):
    numeric_value = coerce_float(bytes_count)
    return numeric_value / 8 if numeric_value is not None else None


def filter_invalid_ip(ip_address):
    try:
        # Check that it parsed to an IP address
        ipaddress.ip_address(ip_address)
        return ip_address
    except ValueError:
        return None


def snake_case_to_title_space(str):
    return " ".join([w.title() for w in str.split("_")])


async def async_call_and_propagate_config_error(func, *args, **kwargs):
    try:
        return await func(*args, **kwargs)
    except (LoginForbiddenException, LoginInvalidException) as err:
        raise ConfigEntryAuthFailed from err


class TpLinkDeco:
    """Class to manage TP-Link Deco device."""

    def __init__(self, mac: str) -> None:
        self.mac = mac

        self.hw_version = None
        self.sw_version = None
        self.device_model = None

        self.name = None
        self.ip_address = None
        self.online = None
        self.internet_online = None
        self.master = None
        self.connection_type = None
        self.interface = None
        self.bssid_band2_4 = None
        self.bssid_band5 = None
        self.backhaul_bssid_band2_4 = None
        self.backhaul_bssid_band5 = None
        self.signal_band2_4 = None
        self.signal_band5 = None
        self.backhaul_speed = None
        self.backhaul_max_speed = None
        self.cpu_usage = None
        self.cpu_usage_raw = None
        self.mem_usage = None
        self.mem_usage_raw = None

    def update(
        self,
        data: dict[str, Any],
    ) -> None:
        self.hw_version = data.get("hardware_ver")
        self.sw_version = data.get("software_ver")
        self.device_model = data.get("device_model")

        custom_nickname = data.get("custom_nickname")
        nickname = data.get("nickname")
        if custom_nickname:
            self.name = normalize_name(custom_nickname)
        elif nickname:
            self.name = normalize_name(snake_case_to_title_space(nickname))
        else:
            self.name = self.mac
        self.ip_address = filter_invalid_ip(data.get("device_ip"))
        self.online = data.get("group_status") == "connected"
        inet = data.get("inet_status")
        if inet is None:
            self.internet_online = None
        elif isinstance(inet, str):
            self.internet_online = inet.lower() in ("online", "connected", "up")
        else:
            self.internet_online = bool(inet)
        self.master = data.get("role") == "master"
        self.connection_type = data.get("connection_type")
        self.bssid_band2_4 = data.get("bssid_2g")
        self.bssid_band5 = data.get("bssid_5g")
        self.backhaul_bssid_band2_4 = data.get("bssid_sta_2g")
        self.backhaul_bssid_band5 = data.get("bssid_sta_5g")
        signal_level = data.get("signal_level", {})
        self.signal_band2_4 = signal_level.get("band2_4")
        self.signal_band5 = signal_level.get("band5")
        self.backhaul_speed = data.get("backhual_speed")
        self.backhaul_max_speed = data.get("backhual_max_speed")


class TpLinkDecoClient:
    """Class to manage TP-Link Deco Client."""

    def __init__(self, mac: str) -> None:
        self.mac = mac
        self.name = None
        self.ip_address = None
        self.online = False
        self.connection_type = None
        self.interface = None
        self.down_kilobytes_per_s = 0
        self.up_kilobytes_per_s = 0
        self.deco_mac = None
        # How deco_mac was read, and every Deco whose list held the client (client_nodes.py).
        self.deco_source = LAST_KNOWN
        self.listed_by = []
        self.last_activity = None

    def update(
        self,
        data: dict[str:Any],
        deco_mac: str,
        utc_point_in_time: datetime,
    ) -> None:
        self.deco_mac = deco_mac
        self.name = normalize_name(data.get("name"))
        self.ip_address = filter_invalid_ip(data.get("ip"))
        self.online = data.get("online")
        self.connection_type = data.get("connection_type")
        self.interface = data.get("interface")
        self.down_kilobytes_per_s = bytes_to_bits(data.get("down_speed", 0))
        self.up_kilobytes_per_s = bytes_to_bits(data.get("up_speed", 0))
        self.last_activity = utc_point_in_time


class TpLinkDecoData:
    """Class for coordinator data."""

    def __init__(
        self,
        master_deco: TpLinkDeco = None,
        decos: dict[str:TpLinkDeco] = None,
    ) -> None:
        self.master_deco = master_deco
        self.decos = {} if decos is None else decos


class TplinkDecoUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TplinkDecoApi,
        config_entry: ConfigEntry,
        update_interval: timedelta = None,
        data: TpLinkDecoData = None,
        device_list_interval_seconds: int = 30,
    ) -> None:
        """Initialize."""
        self.api = api
        self._on_close: list[Callable] = []
        self.device_list_interval_seconds = device_list_interval_seconds
        self._last_device_list_update: float | None = None
        self._force_device_list_refresh = False

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}-decos",
            update_interval=update_interval,
        )
        # Must happen after super().__init__
        self.data = TpLinkDecoData() if data is None else data

        self.paused = False
        self.health = CoordinatorHealth()

    async def _async_update_data(self):
        """Update data via api."""
        if self.paused and not self._force_device_list_refresh:
            _LOGGER.debug("Deco polling is paused")
            return self.data

        started = monotonic()
        try:
            data = await self._async_update_data_internal()
        except Exception as err:
            self.health.record_failure(started, err)
            raise

        self.health.record_success(started)
        return data

    async def _async_update_data_internal(self):
        """Fetch and process Deco data."""

        if self._device_list_refresh_due():
            device_list_started = monotonic()
            _LOGGER.debug("device_list request started")
            try:
                new_decos = await async_call_and_propagate_config_error(
                    self.api.async_list_devices
                )
            except Exception:
                _LOGGER.debug(
                    "device_list request failed duration_seconds=%.3f",
                    monotonic() - device_list_started,
                )
                raise
            self._process_device_list(new_decos)
            self._last_device_list_update = monotonic()
            self._force_device_list_refresh = False
            _LOGGER.debug(
                "device_list request completed duration_seconds=%.3f",
                monotonic() - device_list_started,
            )
        else:
            _LOGGER.debug("device_list request skipped")

        performance_started = monotonic()
        _LOGGER.debug("performance request started")
        try:
            performance_data = await async_call_and_propagate_config_error(
                self.api.async_get_performance
            )
        except TransientConnectionException as err:
            performance_data = None
            _LOGGER.debug(
                "performance request failed duration_seconds=%.3f; "
                "retaining previous values: %s",
                monotonic() - performance_started,
                err,
            )
        else:
            _LOGGER.debug(
                "performance request completed duration_seconds=%.3f",
                monotonic() - performance_started,
            )

        # Zet globale performance data op de master Deco
        result = performance_data.get("result", {}) if performance_data else {}
        master_deco = self.data.master_deco
        if master_deco is not None:
            cpu_raw = result.get("cpu_usage")
            mem_raw = result.get("mem_usage")

            cpu_value = coerce_float(cpu_raw)
            if cpu_value is not None:
                cpu_percent = cpu_value * 100
                master_deco.cpu_usage_raw = round(cpu_percent, 1)

                if master_deco.cpu_usage is not None:
                    master_deco.cpu_usage = round(
                        (master_deco.cpu_usage * 0.7) + (cpu_percent * 0.3), 1
                    )
                else:
                    master_deco.cpu_usage = round(cpu_percent, 1)

            mem_value = coerce_float(mem_raw)
            if mem_value is not None:
                mem_percent = mem_value * 100
                master_deco.mem_usage_raw = round(mem_percent, 1)

                if master_deco.mem_usage is not None:
                    master_deco.mem_usage = round(
                        (master_deco.mem_usage * 0.7) + (mem_percent * 0.3), 1
                    )
                else:
                    master_deco.mem_usage = round(mem_percent, 1)

        return self.data

    def _device_list_refresh_due(self) -> bool:
        """Return whether device_list should be refreshed this cycle."""
        if self._force_device_list_refresh or self._last_device_list_update is None:
            return True
        if self.device_list_interval_seconds == 0:
            return False
        return (
            monotonic() - self._last_device_list_update
            >= self.device_list_interval_seconds
        )

    def _process_device_list(self, new_decos: list[dict[str, Any]]) -> None:
        """Update cached Deco data from a device_list response."""
        old_decos = self.data.decos
        master_deco = None
        deco_added = False
        decos = {}
        for new_deco in new_decos:
            mac = new_deco["mac"]
            deco = old_decos.get(mac)
            if deco is None:
                deco_added = True
                deco = TpLinkDeco(mac)
                _LOGGER.debug("_async_update_data: Found new deco mac=%s", deco.mac)
            deco.update(new_deco)
            decos[mac] = deco
            if deco.master:
                master_deco = deco

        for mac, old_deco in old_decos.items():
            if mac not in decos:
                _LOGGER.debug(
                    "_async_update_data: Deco mac=%s not returned by API, marking offline",
                    mac,
                )
                old_deco.online = False
                old_deco.internet_online = False
                decos[mac] = old_deco

        self.data = TpLinkDecoData(master_deco, decos)

        if deco_added:
            async_dispatcher_send(self.hass, SIGNAL_DECO_ADDED)

    async def async_request_device_refresh(self) -> None:
        """Request an immediate device_list refresh."""
        self._force_device_list_refresh = True
        await self.async_request_refresh()

    @callback
    def on_close(self, func: CALLBACK_TYPE) -> None:
        """Add a function to call when coordinator is closed."""
        self._on_close.append(func)

    async def async_close(self) -> None:
        """Call functions on close."""
        for func in self._on_close:
            try:
                func()
            except Exception as err:
                _LOGGER.error("Error calling on_close function %s: %s", func, err)
        self._on_close.clear()


class TplinkDecoClientUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TplinkDecoApi,
        config_entry: ConfigEntry,
        deco_update_coordinator: TplinkDecoUpdateCoordinator,
        consider_home_seconds: int,
        update_interval: timedelta = None,
        data: dict[str:TpLinkDecoClient] = None,
    ) -> None:
        """Initialize."""
        self.api = api
        self._deco_update_coordinator = deco_update_coordinator
        self._consider_home_seconds = consider_home_seconds
        self._on_close: list[Callable] = []

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}-clients",
            update_interval=update_interval,
        )
        # Must happen after super().__init__
        self.data = {} if data is None else data
        self.has_successful_refresh = False
        self._use_global_client_query = False
        self._next_per_node_probe = 0.0
        self._client_backoff_until = 0.0
        self._client_backoff_seconds = 0.0
        self._last_logged_500_error: str | None = None
        self.health = CoordinatorHealth()

    @property
    def client_query_mode(self) -> str:
        """Return the client query strategy currently in use."""
        return "global_fallback" if self._use_global_client_query else "per_node"

    @property
    def is_backed_off(self) -> bool:
        """Return whether client polling is currently backed off."""
        return monotonic() < self._client_backoff_until

    @property
    def remaining_backoff_seconds(self) -> int:
        """Return the remaining backoff time in seconds."""
        remaining = self._client_backoff_until - monotonic()
        return max(0, int(round(remaining)))

    def _apply_client_backoff(
        self, err: Exception, started: float | None = None
    ) -> None:
        """Apply capped exponential backoff on HTTP 500 response."""
        if self._client_backoff_seconds <= 0.0:
            self._client_backoff_seconds = float(CLIENT_BACKOFF_INITIAL_SECONDS)
        else:
            self._client_backoff_seconds = min(
                self._client_backoff_seconds * 2,
                float(CLIENT_BACKOFF_MAX_SECONDS),
            )
        self._client_backoff_until = monotonic() + self._client_backoff_seconds

        status = getattr(err, "status", 500)
        message = getattr(err, "message", "Internal Server Error")
        error_key = f"{status}_{message}"

        if self._last_logged_500_error != error_key:
            _LOGGER.warning(
                "Client list query returned HTTP %s (%s); backing off for %d seconds and preserving client states",
                status,
                message,
                int(self._client_backoff_seconds),
            )
            self._last_logged_500_error = error_key
        else:
            _LOGGER.debug(
                "Client list query returned HTTP %s (%s); backing off for %d seconds",
                status,
                message,
                int(self._client_backoff_seconds),
            )

        if started is not None:
            self.health.record_backoff(started, err)

    def _reset_client_backoff(self) -> None:
        """Reset exponential backoff after a successful response."""
        if self._client_backoff_seconds > 0.0:
            _LOGGER.info("Client list query recovered after HTTP 500 backoff")
        self._client_backoff_seconds = 0.0
        self._client_backoff_until = 0.0
        self._last_logged_500_error = None

    async def _async_list_clients_per_deco(self, deco_macs: list[str]):
        """List clients per Deco without failing the complete refresh."""
        responses = []
        failed_deco_macs = set()
        for deco_mac in deco_macs:
            try:
                response = await async_call_and_propagate_config_error(
                    self.api.async_list_clients,
                    deco_mac,
                    timeout_error_retries=0,
                )
            except aiohttp.ClientResponseError as err:
                if err.status < 500:
                    raise
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug("Per-node client_list failed for %s: %s", deco_mac, err)
            except TimeoutException as err:
                self.health.timeout_count += 1
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug(
                    "Per-node client_list timed out for %s: %s", deco_mac, err
                )
            except TransientConnectionException as err:
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug(
                    "Per-node client_list connection failed for %s after retries: %s",
                    deco_mac,
                    err,
                )
            else:
                responses.append((deco_mac, response))

        return responses, failed_deco_macs

    async def _async_list_clients_global(self):
        """List all clients once without timeout retries."""
        master_deco = self._deco_update_coordinator.data.master_deco
        deco_macs = [master_deco.mac if master_deco is not None else "default"]
        responses = [
            await async_call_and_propagate_config_error(
                self.api.async_list_clients,
                timeout_error_retries=0,
            )
        ]
        return deco_macs, responses

    async def _async_update_data(self):
        """Update data via api."""
        if self._deco_update_coordinator.paused:
            _LOGGER.debug("Deo client polling is paused")
            return self.data

        if len(self._deco_update_coordinator.data.decos) == 0:
            return self.data

        started = monotonic()
        try:
            data = await self._async_update_data_internal(started)
        except Exception as err:
            self.health.record_failure(started, err)
            raise

        if not self.is_backed_off:
            self.health.record_success(started)
        return data

    async def _async_update_data_internal(self, started: float | None = None):
        """Fetch and process client data."""
        if self.is_backed_off:
            _LOGGER.debug(
                "Client polling is backed off until %.1f (%ds remaining); preserving previous client states",
                self._client_backoff_until,
                self.remaining_backoff_seconds,
            )
            return self.data

        old_clients = self.data
        clients = {}
        client_added = False
        # List clients for all decos if _deco_update_coordinator is not provided
        deco_macs = list(self._deco_update_coordinator.data.decos)
        utc_point_in_time = dt_util.utcnow()

        failed_deco_macs = set()
        per_node_read = False
        should_try_per_node = (
            not self._use_global_client_query
            or monotonic() >= self._next_per_node_probe
        )

        server_500_error = None
        if should_try_per_node:
            (
                deco_client_responses,
                failed_deco_macs,
            ) = await self._async_list_clients_per_deco(deco_macs)
            if deco_client_responses:
                if self._use_global_client_query:
                    _LOGGER.info(
                        "Per-node client_list recovered; leaving global fallback"
                    )
                self._use_global_client_query = False
                per_node_read = True
            else:
                self._use_global_client_query = True
                self._next_per_node_probe = (
                    monotonic() + GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS
                )
                _LOGGER.debug(
                    "All per-node client_list queries failed; using global fallback"
                )
                try:
                    deco_macs, responses = await self._async_list_clients_global()
                    deco_client_responses = list(zip(deco_macs, responses))
                    failed_deco_macs.clear()
                except aiohttp.ClientResponseError as err:
                    if err.status < 500:
                        raise
                    server_500_error = err
                    deco_client_responses = []
        else:
            try:
                deco_macs, responses = await self._async_list_clients_global()
                deco_client_responses = list(zip(deco_macs, responses))
            except aiohttp.ClientResponseError as err:
                if err.status < 500:
                    raise
                server_500_error = err
                deco_client_responses = []

        if server_500_error is not None:
            self._apply_client_backoff(server_500_error, started)
            return self.data

        self._reset_client_backoff()

        if len(deco_client_responses) > 0:
            assigned = assign_client_nodes(
                deco_client_responses,
                per_node_read,
                {mac: client.deco_mac for mac, client in old_clients.items()},
            )
            for client_mac, (
                deco_mac,
                source,
                listed_by,
                deco_client,
            ) in assigned.items():
                client = old_clients.get(client_mac)
                if client is None:
                    client_added = True
                    client = TpLinkDecoClient(client_mac)
                    _LOGGER.debug(
                        "_async_update_data: Found new client mac=%s", client.mac
                    )
                client.update(deco_client, deco_mac, utc_point_in_time)
                client.deco_source = source
                client.listed_by = listed_by
                clients[client_mac] = client

        # Copy over clients no longer online
        for client in old_clients.values():
            mac = client.mac
            if mac not in clients:
                clients[mac] = client
                client.deco_source = LAST_KNOWN
                client.listed_by = []
                if client.deco_mac in failed_deco_macs:
                    continue
                if client.last_activity is None:
                    client.online = False
                else:
                    client.online = (
                        utc_point_in_time - client.last_activity
                    ).total_seconds() < self._consider_home_seconds

        if client_added:
            async_dispatcher_send(self.hass, SIGNAL_CLIENT_ADDED)

        self.has_successful_refresh = True
        return clients

    @callback
    def on_close(self, func: CALLBACK_TYPE) -> None:
        """Add a function to call when coordinator is closed."""
        self._on_close.append(func)

    async def async_close(self) -> None:
        """Call functions on close."""
        for func in self._on_close:
            try:
                func()
            except Exception as err:
                _LOGGER.error("Error calling on_close function %s: %s", func, err)
        self._on_close.clear()
