"""Regression tests for per-Deco TLS certificate metadata."""

import asyncio
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import ssl as stdlib_ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
import pytest

from custom_components.tplink_deco.api import TplinkDecoApi
from custom_components.tplink_deco.const import COORDINATOR_CLIENTS_KEY
from custom_components.tplink_deco.const import COORDINATOR_DECOS_KEY
from custom_components.tplink_deco.const import DOMAIN
from custom_components.tplink_deco.coordinator import TpLinkDeco
from custom_components.tplink_deco.coordinator import TpLinkDecoData
from custom_components.tplink_deco.coordinator import TplinkDecoUpdateCoordinator
from custom_components.tplink_deco.sensor import TplinkDecoDiagnosticSensor
from custom_components.tplink_deco.sensor import async_setup_entry

MASTER_MAC = "02:00:00:00:86:01"
SATELLITE_MAC = "02:00:00:00:86:02"
MASTER_IP = "192.0.2.10"
SATELLITE_IP = "192.0.2.11"
ROUTER_HOST = "https://192.0.2.1:8443"


def _certificate_der(serial_number: int = 0x1234) -> bytes:
    """Build a short-lived synthetic certificate for deterministic parsing tests."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "deco.test")])
    # cryptography's legacy builder methods require naive UTC datetimes.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(serial_number)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )
    return certificate.public_bytes(Encoding.DER)


def _api(
    *,
    host: str = ROUTER_HOST,
    verify_ssl: bool = True,
    use_https: bool = True,
) -> tuple[TplinkDecoApi, MagicMock]:
    """Create an API instance with a mocked HTTP session."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = AsyncMock()
    return (
        TplinkDecoApi(
            session=session,
            host=host,
            username="admin",
            password="synthetic-password",
            verify_ssl=verify_ssl,
            use_https=use_https,
        ),
        session,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("verify_ssl", [True, False])
async def test_certificate_metadata_uses_node_tls_without_http_request(
    verify_ssl: bool,
) -> None:
    """Extract the peer certificate from a node-only TLS handshake."""
    api, session = _api(verify_ssl=verify_ssl)
    certificate_der = _certificate_der()
    ssl_object = MagicMock()
    ssl_object.getpeercert.return_value = certificate_der
    writer = MagicMock()
    writer.get_extra_info.return_value = ssl_object
    writer.wait_closed = AsyncMock()
    open_connection = AsyncMock(return_value=(MagicMock(), writer))

    with patch(
        "custom_components.tplink_deco.api.asyncio.open_connection",
        open_connection,
    ):
        metadata = await api.async_get_certificate_metadata(SATELLITE_IP)

    parsed = x509.load_der_x509_certificate(certificate_der)
    assert metadata == (
        format(parsed.serial_number, "x"),
        parsed.fingerprint(hashes.SHA256()).hex(),
    )
    open_connection.assert_awaited_once()
    request = open_connection.await_args.kwargs
    assert request["host"] == SATELLITE_IP
    assert request["port"] == 8443
    assert request["server_hostname"] == SATELLITE_IP
    assert request["ssl"].verify_mode == (
        stdlib_ssl.CERT_REQUIRED if verify_ssl else stdlib_ssl.CERT_NONE
    )
    assert request["ssl"].check_hostname is verify_ssl
    writer.close.assert_called_once_with()
    writer.wait_closed.assert_awaited_once_with()
    session.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "use_https"),
    [("http://192.0.2.1", True), ("http://192.0.2.1", False)],
)
async def test_http_transport_skips_certificate_handshake(
    host: str, use_https: bool
) -> None:
    """Do not attempt TLS when the effective router transport is HTTP."""
    api, _ = _api(host=host, use_https=use_https)
    with patch(
        "custom_components.tplink_deco.api.asyncio.open_connection",
        new_callable=AsyncMock,
    ) as open_connection:
        assert await api.async_get_certificate_metadata(SATELLITE_IP) is None
    open_connection.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [TimeoutError("synthetic timeout"), OSError("synthetic connection failure")],
)
async def test_certificate_handshake_failure_is_optional(failure: Exception) -> None:
    """Return unavailable metadata for an isolated node transport failure."""
    api, session = _api()
    with patch(
        "custom_components.tplink_deco.api.asyncio.open_connection",
        new_callable=AsyncMock,
    ) as open_connection:
        open_connection.side_effect = failure
        assert await api.async_get_certificate_metadata(SATELLITE_IP) is None
    session.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_certificate_handshake_timeout_is_bounded() -> None:
    """Stop a TLS connection attempt when the configured timeout expires."""
    api, session = _api()
    api._timeout_seconds = 0.01

    async def never_connect(**kwargs: object) -> tuple[object, object]:
        """Wait indefinitely until the API's timeout cancels the connection."""
        await asyncio.Future()

    with patch(
        "custom_components.tplink_deco.api.asyncio.open_connection",
        new_callable=AsyncMock,
    ) as open_connection:
        open_connection.side_effect = never_connect
        assert await api.async_get_certificate_metadata(SATELLITE_IP) is None

    session.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_certificate_is_unavailable_and_closes_tls_stream() -> None:
    """Reject malformed DER data and always close the completed TLS stream."""
    api, _ = _api()
    ssl_object = MagicMock()
    ssl_object.getpeercert.return_value = b"not-a-certificate"
    writer = MagicMock()
    writer.get_extra_info.return_value = ssl_object
    writer.wait_closed = AsyncMock()

    with patch(
        "custom_components.tplink_deco.api.asyncio.open_connection",
        new=AsyncMock(return_value=(MagicMock(), writer)),
    ):
        assert await api.async_get_certificate_metadata(SATELLITE_IP) is None

    writer.close.assert_called_once_with()
    writer.wait_closed.assert_awaited_once_with()


def _node(mac: str, role: str, ip_address: str) -> dict[str, str]:
    """Return an anonymous connected Deco inventory item."""
    return {
        "mac": mac,
        "role": role,
        "group_status": "connected",
        "device_ip": ip_address,
    }


def _coordinator() -> TplinkDecoUpdateCoordinator:
    """Create a real Deco coordinator with deterministic per-node API results."""
    api = MagicMock()
    api.async_list_devices = AsyncMock(
        return_value=[
            _node(MASTER_MAC, "master", MASTER_IP),
            _node(SATELLITE_MAC, "slave", SATELLITE_IP),
        ]
    )
    api.async_get_certificate_metadata = AsyncMock()
    api.async_get_performance = AsyncMock(return_value={"result": {}})
    return TplinkDecoUpdateCoordinator(
        hass=MagicMock(),
        api=api,
        config_entry=MagicMock(entry_id="certificate-mesh"),
    )


@pytest.mark.asyncio
async def test_certificate_updates_are_isolated_to_each_deco() -> None:
    """A failed satellite handshake cannot block or overwrite the master."""
    coordinator = _coordinator()

    async def first_poll(host: str) -> tuple[str, str]:
        """Return a master certificate and fail only the satellite connection."""
        if host == MASTER_IP:
            return "1234", "master-fingerprint"
        raise OSError("synthetic satellite failure")

    coordinator.api.async_get_certificate_metadata.side_effect = first_poll
    with patch("custom_components.tplink_deco.coordinator.async_dispatcher_send"):
        await coordinator._async_update_data()

    master = coordinator.data.decos[MASTER_MAC]
    satellite = coordinator.data.decos[SATELLITE_MAC]
    assert master.serial_number_hex == "1234"
    assert master.x509_sha256_fingerprint == "master-fingerprint"
    assert satellite.serial_number_hex is None
    assert satellite.x509_sha256_fingerprint is None

    async def second_poll(host: str) -> tuple[str, str]:
        """Change only the master certificate while retaining the satellite."""
        if host == MASTER_IP:
            return "5678", "updated-master-fingerprint"
        return "abcd", "satellite-fingerprint"

    coordinator.api.async_get_certificate_metadata.side_effect = second_poll
    await coordinator._async_update_data()

    assert master.serial_number_hex == "5678"
    assert master.x509_sha256_fingerprint == "updated-master-fingerprint"
    assert satellite.serial_number_hex == "abcd"
    assert satellite.x509_sha256_fingerprint == "satellite-fingerprint"


@pytest.mark.asyncio
async def test_certificate_handshakes_are_concurrency_limited() -> None:
    """Bound simultaneous node TLS connections to the configured limit."""
    coordinator = _coordinator()
    decos = [TpLinkDeco(MASTER_MAC), TpLinkDeco(SATELLITE_MAC)]
    decos.extend(
        TpLinkDeco(f"02:00:00:00:86:{index:02x}") for index in range(3, 10)
    )
    for index, deco in enumerate(decos, start=10):
        deco.ip_address = f"192.0.2.{index}"
        deco.online = True
    coordinator.data = TpLinkDecoData(decos[0], {deco.mac: deco for deco in decos})
    coordinator._last_device_list_update = 0.0
    coordinator.device_list_interval_seconds = 0

    active = 0
    peak = 0

    async def record_handshake(host: str) -> tuple[str, str]:
        """Measure active mocked TLS handshakes without real network access."""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return "1", "fingerprint"

    coordinator.api.async_get_certificate_metadata.side_effect = record_handshake
    with patch("custom_components.tplink_deco.coordinator.async_dispatcher_send"):
        await coordinator._async_update_data()

    assert peak <= 4


@pytest.mark.asyncio
async def test_certificate_sensors_are_discovered_per_node() -> None:
    """Register stable, disabled-by-default certificate sensors on each Deco."""
    master = TpLinkDeco(MASTER_MAC)
    master.master = True
    satellite = TpLinkDeco(SATELLITE_MAC)
    coordinator = MagicMock()
    coordinator.data = TpLinkDecoData(
        master, {MASTER_MAC: master, SATELLITE_MAC: satellite}
    )
    coordinator.config_entry = None
    coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    clients = MagicMock()
    clients.data = {}
    clients.has_successful_refresh = False
    clients.async_add_listener = MagicMock(return_value=MagicMock())
    added = MagicMock()
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "certificate-mesh": {
                COORDINATOR_DECOS_KEY: coordinator,
                COORDINATOR_CLIENTS_KEY: clients,
            }
        }
    }

    with (
        patch(
            "custom_components.tplink_deco.sensor.async_dispatcher_connect",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.tplink_deco.sensor.entity_registry.async_get",
            return_value=MagicMock(
                async_get_entity_id=MagicMock(return_value=None)
            ),
        ),
    ):
        await async_setup_entry(
            hass, SimpleNamespace(entry_id="certificate-mesh"), added
        )

    master.serial_number_hex = "1234"
    master.x509_sha256_fingerprint = "master-fingerprint"
    satellite.serial_number_hex = "abcd"
    satellite.x509_sha256_fingerprint = "satellite-fingerprint"
    discover = coordinator.async_add_listener.call_args_list[0].args[0]
    discover()

    def certificate_entities() -> list[TplinkDecoDiagnosticSensor]:
        """Return only the two new per-Deco TLS diagnostic sensors."""
        return [
            entity
            for call in added.call_args_list
            for entity in call.args[0]
            if isinstance(entity, TplinkDecoDiagnosticSensor)
            and entity.entity_description.key
            in {"serial_number_hex", "x509_sha256_fingerprint"}
        ]

    entities = certificate_entities()
    by_id = {entity.unique_id: entity for entity in entities}

    assert set(by_id) == {
        f"{MASTER_MAC}_serial_number_hex",
        f"{MASTER_MAC}_x509_sha256_fingerprint",
        f"{SATELLITE_MAC}_serial_number_hex",
        f"{SATELLITE_MAC}_x509_sha256_fingerprint",
    }
    assert by_id[f"{MASTER_MAC}_serial_number_hex"].native_value == "1234"
    assert by_id[f"{SATELLITE_MAC}_serial_number_hex"].native_value == "abcd"
    assert (
        by_id[f"{MASTER_MAC}_serial_number_hex"].device_info["identifiers"]
        == {(DOMAIN, MASTER_MAC)}
    )
    assert (
        by_id[f"{SATELLITE_MAC}_serial_number_hex"].device_info["identifiers"]
        == {(DOMAIN, SATELLITE_MAC)}
    )
    assert all(
        entity.entity_description.entity_registry_enabled_default is False
        for entity in entities
    )

    master.serial_number_hex = "5678"
    master.x509_sha256_fingerprint = "updated-master-fingerprint"
    discover()
    assert by_id[f"{MASTER_MAC}_serial_number_hex"].native_value == "5678"
    assert by_id[f"{SATELLITE_MAC}_serial_number_hex"].native_value == "abcd"
    assert len(certificate_entities()) == 4

    satellite.serial_number_hex = None
    satellite.x509_sha256_fingerprint = None
    discover()
    assert by_id[f"{SATELLITE_MAC}_serial_number_hex"].native_value is None
    assert by_id[f"{SATELLITE_MAC}_x509_sha256_fingerprint"].native_value is None
