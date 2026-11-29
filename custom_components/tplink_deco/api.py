import asyncio
import base64
from collections.abc import Callable
import hashlib
import json
import logging
import math
import re
import secrets
import ssl as stdlib_ssl
from typing import Any
from urllib.parse import quote_plus
from urllib.parse import urljoin
from urllib.parse import urlsplit

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA
import aiohttp
from aiohttp.hdrs import CONTENT_TYPE
from aiohttp.hdrs import SET_COOKIE
import async_timeout
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher
from cryptography.hazmat.primitives.ciphers import algorithms
from cryptography.hazmat.primitives.ciphers import modes
import homeassistant.util.ssl as ssl

from .const import DEFAULT_TIMEOUT_ERROR_RETRIES
from .const import DEFAULT_TIMEOUT_SECONDS
from .exceptions import EmptyDataException
from .exceptions import ForbiddenException
from .exceptions import HttpsRequiredException
from .exceptions import InvalidClientListException
from .exceptions import LoginForbiddenException
from .exceptions import LoginInvalidException
from .exceptions import TimeoutException
from .exceptions import TransientConnectionException
from .exceptions import UnexpectedApiException
from .exceptions import UnsafeRedirectException
from .system_log import MAX_SYSTEM_LOG_BYTES
from .system_log import SystemLogLevel
from .system_log import decode_system_log

AES_KEY_BYTES = 16
MIN_AES_KEY = 10 ** (AES_KEY_BYTES - 1)
MAX_AES_KEY = (10**AES_KEY_BYTES) - 1

PKCS1_v1_5_HEADER_BYTES = 11

_LOGGER: logging.Logger = logging.getLogger(__name__)
LEGACY_ERROR_DECODING_PATTERN = re.compile(r"^<Error Decoding (.*)>$")
SYSTEM_LOG_CONTEXT = "Get System Log"


def normalize_name(name: str | None) -> str | None:
    """Restore raw names from placeholders created by older integration versions."""
    if not name:
        return name

    match = LEGACY_ERROR_DECODING_PATTERN.fullmatch(name)
    return match.group(1) if match else name


def byte_len(n: int) -> int:
    return (int(math.log2(n)) + 8) >> 3


def decode_name_with_fallback(name: str | None) -> str | None:
    """Decode base64 UTF-8 names, preserving unencoded names from legacy firmware."""
    if not name:
        return name

    try:
        return normalize_name(base64.b64decode(name, validate=True).decode("utf-8"))
    except (UnicodeError, ValueError):
        return normalize_name(name)


def rsa_encrypt(n: int, e: int, plaintext: bytes) -> bytes:
    """
    RSA encrypts plaintext. TP-Link breaks the plaintext down into blocks and concatenates the output.
    :param n: The RSA public key's n value
    :param e: The RSA public key's e value
    :param plaintext: The data to encrypt
    :return: RSA encrypted ciphertext
    """
    public_key = RSA.construct((n, e)).publickey()
    encryptor = PKCS1_v1_5.new(public_key)
    block_size = byte_len(n)
    bytes_per_block = block_size - PKCS1_v1_5_HEADER_BYTES

    encrypted_text = ""
    text_bytes = len(plaintext)
    index = 0
    while index < text_bytes:
        content_num_bytes = min(bytes_per_block, text_bytes - index)
        content = plaintext[index : index + content_num_bytes]
        encrypted_text += encryptor.encrypt(content).hex()
        index += content_num_bytes

    return encrypted_text


def aes_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """
    AES-CBC encrypt with PKCS #7 padding. This matches the AES options on TP-Link routers.
    :param key: The AES key
    :param iv: The AES IV
    :param plaintext: Data to encrypt
    :return: Ciphertext
    """
    padder = padding.PKCS7(algorithms.AES.block_size).padder()
    plaintext_bytes: bytes = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(plaintext_bytes) + encryptor.finalize()
    return ciphertext


def aes_decrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """
    AES-CBC decrypt with PKCS #7 padding.
    :param key: The AES key
    :param iv: The AES IV
    :param plaintext: Data to encrypt
    :return: Ciphertext
    """
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    ciphertext = decryptor.update(plaintext) + decryptor.finalize()
    return ciphertext


def check_data_error_code(context, data):
    error_code = data.get("error_code") or data.get("errorcode")
    if error_code:
        if error_code == "timeout":
            raise TimeoutException('Deco API response error_code="timeout"')

        # Codes and firmware payloads can contain attacker-controlled strings.
        _LOGGER.debug("Deco API returned an error code")
        safe_code = error_code if type(error_code) is int else "unknown"
        raise UnexpectedApiException(f"Deco API error_code={safe_code}")


class TplinkDecoApi:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
        verify_ssl: bool,
        timeout_error_retries: int = DEFAULT_TIMEOUT_ERROR_RETRIES,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        *,
        use_https: bool = True,
    ) -> None:
        if not isinstance(use_https, bool):
            raise ValueError("Use HTTPS must be enabled or disabled")
        if not use_https and urlsplit(host).scheme != "http":
            raise ValueError("HTTP-only Deco connections require an HTTP host URL")
        self._use_https = use_https
        self._verify_ssl = verify_ssl
        self._host = host
        self._username = username
        self._password = password
        self._session = session
        self._timeout_error_retries = timeout_error_retries
        self._timeout_seconds = timeout_seconds
        self._auth_errors = 0

        self._aes_key = None
        self._aes_key_bytes = None
        self._aes_iv = None
        self._aes_iv_bytes = None

        self._password_rsa_n = None
        self._password_rsa_e = None
        self._sign_rsa_n = None
        self._sign_rsa_e = None

        self._login_future = None
        self._seq = None
        self._stok = None
        self._cookie = None

        if verify_ssl:
            self._ssl_context = None
        else:
            context = ssl.get_default_no_verify_context()
            self._ssl_context = context

    async def async_get_certificate_metadata(
        self, host: str
    ) -> tuple[str, str] | None:
        """Read a node's TLS peer certificate without sending an HTTP request."""
        if (
            not isinstance(host, str)
            or not host
            or not self._use_https
            or urlsplit(self._host).scheme != "https"
        ):
            return None

        writer: asyncio.StreamWriter | None = None
        try:
            port = urlsplit(self._host).port or 443
            ssl_context = (
                stdlib_ssl.create_default_context()
                if self._verify_ssl
                else ssl.get_default_no_verify_context()
            )
            async with asyncio.timeout(self._timeout_seconds):
                _, writer = await asyncio.open_connection(
                    host=host,
                    port=port,
                    ssl=ssl_context,
                    server_hostname=host,
                )
                ssl_object = writer.get_extra_info("ssl_object")
                certificate = (
                    ssl_object.getpeercert(binary_form=True)
                    if ssl_object is not None
                    else None
                )
                if not isinstance(certificate, bytes) or not certificate:
                    return None

                parsed_certificate = x509.load_der_x509_certificate(certificate)
                return (
                    format(parsed_certificate.serial_number, "x"),
                    parsed_certificate.fingerprint(hashes.SHA256()).hex(),
                )
        except (OSError, TimeoutError, ValueError):
            return None
        finally:
            if writer is not None:
                writer.close()
                try:
                    async with asyncio.timeout(self._timeout_seconds):
                        await writer.wait_closed()
                except OSError:
                    pass

    # Return list of deco devices
    async def async_list_devices(self) -> dict:
        return await self._async_call_with_retry(self._async_list_devices)

    async def _async_list_devices(self) -> dict:
        await self.async_login_if_needed()

        context = "List Devices"
        device_list_payload = {"operation": "read"}
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/device",
            params={"form": "device_list"},
            data=self._encode_payload(device_list_payload),
        )
        data = self._decrypt_data(context, response_json["data"])
        self._check_authenticated_data_error_code(context, data)

        try:
            device_list = data["result"]["device_list"]
            _LOGGER.debug("List devices device_count=%d", len(device_list))

            for device in device_list:
                custom_nickname = device.get("custom_nickname")
                if custom_nickname is not None:
                    device["custom_nickname"] = decode_name_with_fallback(
                        custom_nickname
                    )

            return device_list
        except Exception as err:
            _LOGGER.error("Deco device-list parsing failed (%s)", type(err).__name__)
            raise

    # Reboot decos.
    async def async_reboot_decos(self, deco_macs: list[str]) -> None:
        """Retry rejected authentication once, never an unconfirmed reboot."""
        await self._async_call_with_retry(
            self._async_reboot_decos,
            deco_macs,
            timeout_error_retries=0,
            transient_error_retries=0,
        )

    async def _async_reboot_decos(self, deco_macs: list[str]) -> None:
        """Submit a reboot request with the current authenticated session."""
        await self.async_login_if_needed()

        context = "Reboot Decos"
        client_payload = {
            "operation": "reboot",
            "params": {"mac_list": [{"mac": mac} for mac in deco_macs]},
        }
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/device",
            params={"form": "system"},
            data=self._encode_payload(client_payload),
        )

        encrypted = (
            response_json.get("data") if isinstance(response_json, dict) else None
        )
        if not isinstance(encrypted, str) or not encrypted:
            # Firmware may disconnect after accepting the write.
            raise UnexpectedApiException("Deco did not confirm the reboot")
        data = self._decrypt_data(context, encrypted)
        self._check_authenticated_data_error_code(context, data)
        _LOGGER.debug("Deco reboot request accepted")

    async def async_get_wireless(self) -> dict[str, Any]:
        """Read optional wireless status without additional timeout retries."""
        return await self._async_call_with_retry(
            self._async_get_wireless, timeout_error_retries=0
        )

    async def _async_get_wireless(self) -> dict[str, Any]:
        """Return a validated WiFi mapping without logging its contents."""
        await self.async_login_if_needed()
        context = "Get wireless status"
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/wireless",
            params={"form": "wlan"},
            data=self._encode_payload({"operation": "read"}),
        )
        if not isinstance(response_json, dict):
            raise UnexpectedApiException("Wireless status response is malformed")
        encrypted_data = response_json.get("data")
        if not isinstance(encrypted_data, str):
            raise UnexpectedApiException("Wireless status encrypted data is missing")

        payload = self._decrypt_data(context, encrypted_data)
        if not isinstance(payload, dict):
            raise UnexpectedApiException("Wireless status response is malformed")
        error_code = payload.get("error_code") or payload.get("errorcode")
        if error_code in (-5002, "-5002"):
            self.clear_auth()
            raise EmptyDataException("Wireless status authentication expired")
        if error_code == "timeout":
            raise TimeoutException("Wireless status request timed out")
        if error_code not in (0, None, ""):
            raise UnexpectedApiException("Wireless status request was rejected")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise UnexpectedApiException("Wireless status response is malformed")
        return result

    async def async_set_iot_wireless(
        self, enabled: bool, owner_is_current: Callable[[], bool]
    ) -> None:
        """Send one guarded, encrypted IoT WiFi enable command without retries."""
        if type(enabled) is not bool:
            raise ValueError("IoT WiFi state must be a boolean")
        if not callable(owner_is_current):
            raise ValueError("IoT WiFi requires a master ownership guard")
        if not owner_is_current():
            raise UnexpectedApiException("IoT WiFi master is no longer current")

        await self.async_login_if_needed()
        # Authentication can await; never send a command for a superseded master.
        if not owner_is_current():
            raise UnexpectedApiException("IoT WiFi master changed before the write")

        failed = False
        try:
            response = await self._async_post(
                "Set IoT WiFi",
                f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/wireless",
                params={"form": "wlan"},
                data=self._encode_payload(
                    {
                        "operation": "write",
                        "params": {"iot": {"host": {"enable": enabled}}},
                    }
                ),
            )
            ciphertext = response.get("data") if isinstance(response, dict) else None
            if not isinstance(ciphertext, str) or not ciphertext:
                failed = True
            else:
                # Reuse the WLAN decoder's privacy-safe error boundary.
                payload = self._decrypt_data("Get wireless status", ciphertext)
                status = (
                    payload.get("error_code", payload.get("errorcode"))
                    if isinstance(payload, dict)
                    else None
                )
                failed = (
                    type(status) is not int
                    or status != 0
                    or not isinstance(payload.get("result"), dict)
                )
        except Exception:
            # Never replay an uncertain write or surface a token-bearing cause.
            failed = True
        if failed or not owner_is_current():
            raise UnexpectedApiException(
                "IoT WiFi change could not be confirmed; refresh router state"
            )

    async def async_get_mobile_data_usage(self) -> int | None:
        """Read optional mobile WAN usage in KiB without extra timeout retries."""
        return await self._async_call_with_retry(
            self._async_get_mobile_data_usage, timeout_error_retries=0
        )

    async def _async_get_mobile_data_usage(self) -> int | None:
        """Parse a supported firmware's read-only encrypted usage response."""
        await self.async_login_if_needed()
        context = "Get mobile data usage"
        response = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/network",
            params={"form": "internet"},
            data=self._encode_payload({"operation": "read"}),
        )
        if not isinstance(response, dict) or not isinstance(response.get("data"), str):
            raise UnexpectedApiException("Mobile data response is malformed")

        payload = self._decrypt_data(context, response["data"])
        if not isinstance(payload, dict):
            raise UnexpectedApiException("Mobile data response is malformed")
        error_code = payload.get("error_code") or payload.get("errorcode")
        if error_code in (-5002, "-5002"):
            self.clear_auth()
            raise EmptyDataException("Mobile data authentication expired")
        if error_code == "timeout":
            raise TimeoutException("Mobile data request timed out")
        if error_code not in (0, None, ""):
            raise UnexpectedApiException("Mobile data request was rejected")

        result = payload.get("result")
        if not isinstance(result, dict):
            raise UnexpectedApiException("Mobile data response is malformed")
        mobile = result.get("mobile_cpe")
        if not isinstance(mobile, dict):
            return None
        value = mobile.get("data_usage")
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 0 <= value <= 2**63 - 1 else None
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            parsed = int(value) if len(value) <= 19 else None
            return parsed if parsed is not None and parsed <= 2**63 - 1 else None
        return None

    async def async_get_system_log(
        self, level: SystemLogLevel = SystemLogLevel.ALL
    ) -> str:
        """Return a bounded plain-text log snapshot after the usual auth retry."""
        return await self._async_call_with_retry(
            self._async_get_system_log,
            level,
            timeout_error_retries=0,
            transient_error_retries=0,
        )

    async def _async_get_system_log(self, level: SystemLogLevel) -> str:
        """Build the log snapshot through the encrypted LuCI endpoint."""
        await self.async_login_if_needed()
        if getattr(self, "_outer_id", None) is not None:
            raise UnexpectedApiException(
                "System log export is unsupported on legacy sessions"
            )
        response = await self._async_post(
            SYSTEM_LOG_CONTEXT,
            self._log_export_url(),
            params={"form": "feedback_log"},
            data=self._encode_payload(
                {"operation": "build", "params": {"level": int(level)}}
            ),
        )
        if not isinstance(response, dict) or not isinstance(response.get("data"), str):
            raise UnexpectedApiException("System log build response is malformed")
        payload = self._decrypt_data(SYSTEM_LOG_CONTEXT, response["data"])
        if not isinstance(payload, dict):
            raise UnexpectedApiException("System log build response is malformed")
        error_code = payload.get("error_code") or payload.get("errorcode")
        if error_code in (-5002, "-5002"):
            self.clear_auth()
            raise EmptyDataException("System log authentication expired")
        if error_code == "timeout":
            raise TimeoutException("System log build timed out")
        if error_code not in (0, None, ""):
            raise UnexpectedApiException("System log build was rejected")
        return await self._async_save_system_log()

    def _log_export_url(self) -> str:
        """Return the authenticated URL without logging its LuCI token."""
        return f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/log_export"

    @staticmethod
    def _parse_system_log_error(
        body: bytes, content_type: str
    ) -> dict[str, Any] | None:
        """Recognize firmware error JSON without trusting its MIME type."""
        declared_json = content_type == "application/json"
        if not declared_json:
            if content_type not in ("text/plain", "application/octet-stream"):
                return None
            if not body.lstrip().startswith(b"{") or (
                b'"errorcode"' not in body and b'"error_code"' not in body
            ):
                return None
        try:
            if declared_json:
                parsed = json.loads(body)
            else:
                # Only a single JSON object can be a firmware error envelope.
                # A second JSON Lines record is ordinary log content, even
                # when the first record contains a nested error-code field.
                log_text = body.decode("utf-8").lstrip()
                parsed, end_index = json.JSONDecoder().raw_decode(log_text)
                if log_text[end_index:].strip():
                    return None
        except (UnicodeError, ValueError, TypeError, RecursionError):
            raise UnexpectedApiException("System log response is malformed") from None
        if not isinstance(parsed, dict):
            if declared_json:
                raise UnexpectedApiException("System log response is malformed")
            return None
        if declared_json or "errorcode" in parsed or "error_code" in parsed:
            return parsed
        return None

    async def _async_save_system_log(self) -> str:
        """Fetch the unencrypted Save Log response without logging its content."""
        form = aiohttp.FormData()
        form.add_field("operation", "save")
        cookies = {}
        if self._cookie and self._cookie.startswith("sysauth="):
            cookies["sysauth"] = self._cookie.partition("=")[2]
        try:
            async with asyncio.timeout(self._timeout_seconds):
                response = await self._async_post_with_transport_policy(
                    self._log_export_url(),
                    params={"form": "save_log"},
                    data=form,
                    cookies=cookies,
                    ssl=self._ssl_context,
                )
                try:
                    response.raise_for_status()
                    self._update_https_host_after_redirect(response)
                    # read(n) may yield fewer than n bytes even when more
                    # data remains; keep reading until EOF under a hard cap.
                    buffer = bytearray()
                    while True:
                        chunk = await response.content.read(
                            min(65536, MAX_SYSTEM_LOG_BYTES + 1 - len(buffer))
                        )
                        if not chunk:
                            break
                        buffer.extend(chunk)
                        if len(buffer) > MAX_SYSTEM_LOG_BYTES:
                            raise UnexpectedApiException(
                                "System log snapshot exceeds size limit"
                            )
                    body = bytes(buffer)
                    # Firmware may mislabel auth-error JSON as plain text;
                    # never write those responses into a sensitive log file.
                    error = self._parse_system_log_error(body, response.content_type)
                    if error is not None:
                        error_code = error.get("errorcode") or error.get("error_code")
                        if error_code in ("timeout", -5002, "-5002"):
                            self.clear_auth()
                            raise EmptyDataException(
                                "System log authentication expired"
                            )
                        raise UnexpectedApiException("System log download was rejected")
                    if response.content_type not in (
                        "text/plain",
                        "application/gzip",
                        "application/x-gzip",
                        "application/x-tar",
                        "application/octet-stream",
                    ):
                        raise UnexpectedApiException(
                            "System log snapshot content type is unsupported"
                        )
                    if response.content_type != "text/plain" and not (
                        body.startswith(b"\x1f\x8b") or body[257:262] == b"ustar"
                    ):
                        raise UnexpectedApiException(
                            "System log snapshot content type is unsupported"
                        )
                    # Tar scans and gzip inflation are CPU-bound and must not
                    # block Home Assistant's running event loop.
                    return await asyncio.to_thread(decode_system_log, body)
                finally:
                    response.release()
        except asyncio.TimeoutError:
            raise TimeoutException("System log request timed out") from None
        except aiohttp.ClientResponseError as error:
            if error.status in (401, 403):
                self.clear_auth()
                raise ForbiddenException("System log authentication expired") from None
            raise UnexpectedApiException("System log HTTP request failed") from None
        except (
            aiohttp.ClientPayloadError,
            aiohttp.ServerDisconnectedError,
            asyncio.IncompleteReadError,
            ConnectionResetError,
            BrokenPipeError,
        ):
            raise TransientConnectionException(
                "System log response incomplete"
            ) from None
        except (aiohttp.ClientError, OSError):
            raise UnexpectedApiException("System log transport failed") from None

    # Return performance data (CPU / memory)
    async def async_get_performance(self) -> dict:
        return await self._async_call_with_retry(self._async_get_performance)

    async def _async_get_performance(self) -> dict:
        await self.async_login_if_needed()

        context = "Get Performance"
        performance_payload = {"operation": "read"}

        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/network",
            params={"form": "performance"},
            data=self._encode_payload(performance_payload),
        )

        data = self._decrypt_data(context, response_json["data"])
        self._check_authenticated_data_error_code(context, data)
        return data

    # Return list of clients. Default lists clients for all decos.
    async def async_list_clients(
        self, deco_mac: str = "default", *, timeout_error_retries: int | None = None
    ) -> list[dict[str, Any]]:
        """List clients with an optional per-request timeout retry budget."""
        if timeout_error_retries is not None and (
            isinstance(timeout_error_retries, bool)
            or not isinstance(timeout_error_retries, int)
            or timeout_error_retries < 0
        ):
            raise ValueError("Timeout retries must be a non-negative integer")

        return await self._async_call_with_retry(
            self._async_list_clients,
            deco_mac,
            timeout_error_retries=timeout_error_retries,
        )

    async def _async_list_clients(self, deco_mac: str) -> list[dict[str, Any]]:
        """Read a validated client-list container for one Deco node."""
        await self.async_login_if_needed()

        context = f"List Clients {deco_mac}"
        client_payload = {"operation": "read", "params": {"device_mac": deco_mac}}
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/client",
            params={"form": "client_list"},
            data=self._encode_payload(client_payload),
        )

        data = self._decrypt_data(context, response_json["data"])
        self._check_authenticated_data_error_code(context, data)

        try:
            client_list = data["result"]["client_list"]
            # Some firmware encodes an explicitly empty client list as an
            # empty object or string. The legacy extra branch processed both
            # as zero clients, but newer strict validation rejected them.
            # Do not normalize missing, non-empty or malformed responses.
            if isinstance(client_list, (dict, str)) and not client_list:
                _LOGGER.debug(
                    "Deco client-list normalized empty %s response",
                    type(client_list).__name__,
                )
                client_list = []
            # Never interpret an unrecognized firmware response as an empty
            # client list. The coordinator can isolate this failed node.
            if not isinstance(client_list, list):
                _LOGGER.debug(
                    "Deco client-list rejected unsupported %s type",
                    type(client_list).__name__,
                )
                raise InvalidClientListException(
                    "Deco client-list response must be a list"
                )
            # client_list is only the connected clients
            _LOGGER.debug("Deco client-list client_count=%d", len(client_list))

            for client in client_list:
                client["name"] = decode_name_with_fallback(client["name"])

            return client_list
        except InvalidClientListException:
            # This peer is marked incomplete by the client coordinator.
            # Avoid an ERROR message on every scheduled poll.
            raise
        except Exception as err:
            _LOGGER.error("Deco client-list parsing failed (%s)", type(err).__name__)
            raise

    def _generate_aes_key_and_iv(self):
        # TPLink requires key and IV to be a 16 digit number (no leading 0s)
        self._aes_key = secrets.randbelow(MAX_AES_KEY - MIN_AES_KEY) + MIN_AES_KEY
        self._aes_iv = secrets.randbelow(MAX_AES_KEY - MIN_AES_KEY) + MIN_AES_KEY
        self._aes_key_bytes = str(self._aes_key).encode("utf-8")
        self._aes_iv_bytes = str(self._aes_iv).encode("utf-8")
        _LOGGER.debug("Deco request encryption initialized")

    # Fetch password RSA keys
    async def _async_fetch_keys(self):
        context = "Fetch keys"
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok=/login",
            params={"form": "keys"},
            data=json.dumps({"operation": "read"}),
        )

        try:
            keys = response_json["result"]["password"]
            self._password_rsa_n = int(keys[0], 16)
            self._password_rsa_e = int(keys[1], 16)
            _LOGGER.debug("Deco password encryption key received")

        except Exception as err:
            _LOGGER.error("Deco password key parsing failed (%s)", type(err).__name__)
            raise

    # Fetch sign RSA keys and seq no
    async def _async_fetch_auth(self):
        context = "Fetch auth"
        response_json = await self._async_post(
            context,
            f"{self._host}/cgi-bin/luci/;stok=/login",
            params={"form": "auth"},
            data=json.dumps({"operation": "read"}),
        )

        try:
            auth_result = response_json["result"]
            auth_key = auth_result["key"]
            self._sign_rsa_n = int(auth_key[0], 16)
            _LOGGER.debug("Deco request signing key received")
            self._sign_rsa_e = int(auth_key[1], 16)
            self._seq = auth_result["seq"]

        except Exception as err:
            _LOGGER.error(
                "Deco signing parameters parsing failed (%s)", type(err).__name__
            )
            raise

    async def async_login_if_needed(self):
        if self._seq is None or self._stok is None or self._cookie is None:
            await self.async_login()

    async def async_login(self) -> None:
        """Share one login while isolating waiter and owner cancellation."""
        if self._login_future is not None:
            # Cancelling a waiting poll must not cancel the shared login.
            await asyncio.shield(self._login_future)
            return

        login_future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._login_future = login_future
        try:
            await self._async_login()
        except asyncio.CancelledError:
            # An interrupted login may have only a partial session.
            self.clear_auth()
            login_future.cancel()
            raise
        except Exception as err:
            login_future.set_exception(err)
            raise
        else:
            login_future.set_result(True)
        finally:
            # Retrieve an owner failure even when nobody joined the login.
            # Never await the future here: cancellation must not deadlock.
            if login_future.done() and not login_future.cancelled():
                login_future.exception()
            if self._login_future is login_future:
                self._login_future = None

    async def _async_login(self):
        if self._aes_key is None:
            self._generate_aes_key_and_iv()
        if self._password_rsa_n is None:
            await self._async_fetch_keys()
        if self._seq is None:
            await self._async_fetch_auth()

        password_encrypted = rsa_encrypt(
            self._password_rsa_n, self._password_rsa_e, self._password.encode()
        )

        login_payload = {
            "params": {"password": password_encrypted},
            "operation": "login",
        }
        context = "Login"
        try:
            response_json = await self._async_post(
                context,
                f"{self._host}/cgi-bin/luci/;stok=/login",
                params={"form": "login"},
                data=self._encode_payload(login_payload),
            )
        except ForbiddenException as err:
            raise LoginForbiddenException(
                (
                    "Login auth error. Likely caused by logging in with admin account on another device."
                    " See https://github.com/amosyuen/ha-tplink-deco#manager-account."
                )
            ) from err

        data = self._decrypt_data(context, response_json["data"])
        error_code = data.get("error_code")
        result = data.get("result")
        if error_code != 0:
            if error_code == -5002:
                self.clear_auth()
                attempts = result.get("attemptsAllowed", "unknown")
                raise LoginInvalidException(attempts)
            raise UnexpectedApiException("Deco login request was rejected")
        check_data_error_code(context, data)

        try:
            self._stok = result["stok"]
            _LOGGER.debug("Deco authenticated session established")
        except Exception as err:
            _LOGGER.error("Deco login result parsing failed (%s)", type(err).__name__)
            raise UnexpectedApiException("Deco login response is malformed") from None

        if self._cookie is None:
            raise UnexpectedApiException(
                "Login response did not have a Set-Cookie header"
            )

        # Login success
        self._auth_errors = 0

    async def _async_post_with_transport_policy(
        self, url: str, **request_kwargs: Any
    ) -> aiohttp.ClientResponse:
        """Reject untrusted redirects and use HTTPS only when permitted."""
        response = await self._session.post(
            url, allow_redirects=False, **request_kwargs
        )
        status = response.status
        if not isinstance(status, int) or status not in (301, 302, 303, 307, 308):
            return response

        location = response.headers.get("Location")
        response.release()
        if not isinstance(location, str) or not location:
            raise UnsafeRedirectException("Deco returned an invalid redirect") from None

        original = urlsplit(url)
        redirected = urlsplit(urljoin(url, location))
        if (
            original.scheme != "http"
            or redirected.hostname != original.hostname
            or redirected.scheme != "https"
            or redirected.username is not None
            or redirected.password is not None
            or redirected.fragment
            or redirected.path != original.path
        ):
            raise UnsafeRedirectException(
                "Deco returned a redirect outside the permitted HTTPS origin"
            ) from None
        if not self._use_https:
            raise HttpsRequiredException(
                "Deco requires HTTPS; enable Use HTTPS in integration settings"
            ) from None
        if status not in (307, 308):
            raise UnsafeRedirectException(
                "Deco returned a redirect that cannot preserve its POST method"
            ) from None

        # Keep the original URL path and request params. A redirect may only
        # change this router's transport and port, never its API endpoint.
        target_origin = f"{redirected.scheme}://{redirected.netloc}"
        target_url = f"{target_origin}{original.path}"
        redirected_response = await self._session.post(
            target_url, allow_redirects=False, **request_kwargs
        )
        final_status = redirected_response.status
        if isinstance(final_status, int) and 300 <= final_status < 400:
            redirected_response.release()
            raise UnsafeRedirectException("Deco returned multiple redirects") from None
        if isinstance(final_status, int) and final_status < 400:
            self._host = target_origin
            _LOGGER.debug("Deco API switched to HTTPS after same-host 307 redirect")
        return redirected_response

    def _update_https_host_after_redirect(
        self, response: aiohttp.ClientResponse
    ) -> None:
        """Upgrade only after a same-router HTTP 307 redirect to HTTPS."""
        if (
            not self._use_https
            or not response.history
            or not self._host.startswith("http://")
        ):
            return

        first_response = response.history[0]
        configured_hostname = urlsplit(self._host).hostname
        if (
            first_response.status != 307
            or first_response.url.scheme != "http"
            or response.url.scheme != "https"
            or not configured_hostname
            or first_response.url.host != configured_hostname
            or response.url.host != configured_hostname
        ):
            return

        # Follow the redirected HTTPS port as well as its scheme.
        self._host = str(response.url.origin())
        _LOGGER.debug("Deco API switched to HTTPS after same-host 307 redirect")

    async def _async_post(
        self,
        context: str,
        url: str,
        params: dict[str:Any],
        data: Any,
    ) -> dict:
        """Send a Deco API request and detect expiration of authenticated sessions."""
        authenticated_request = self._stok not in (None, "") and url.startswith(
            f"{self._host}/cgi-bin/luci/;stok={self._stok}/"
        )
        mobile_usage_request = (
            context == "Get mobile data usage" and params.get("form") == "internet"
        )
        system_log_build_request = (
            context == SYSTEM_LOG_CONTEXT and params.get("form") == "feedback_log"
        )
        private_status_request = (
            params.get("form") == "wlan"
            or mobile_usage_request
            or system_log_build_request
        )
        private_label = (
            "System log"
            if system_log_build_request
            else ("Mobile data" if mobile_usage_request else "Wireless status")
        )
        headers = {CONTENT_TYPE: "application/json"}
        # Gebruik een dictionary voor cookies in plaats van een string in headers
        request_cookies = {}
        if self._cookie is not None:
            try:
                # Split 'sysauth=abc' naar {'sysauth': 'abc'}
                cookie_parts = self._cookie.split("=", 1)
                if len(cookie_parts) == 2:
                    request_cookies[cookie_parts[0]] = cookie_parts[1]
            except Exception:
                _LOGGER.warning("Could not parse session cookie")
        forbidden_message: str | None = None
        try:
            async with async_timeout.timeout(self._timeout_seconds):
                response = await self._async_post_with_transport_policy(
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    cookies=request_cookies,  # Gebruik de cookies parameter
                    ssl=self._ssl_context,
                )
                response.raise_for_status()
                self._update_https_host_after_redirect(response)

                # Verbeterde extractie: loop door alle Set-Cookie headers
                for cookie_header in response.headers.getall(SET_COOKIE, []):
                    match = re.search(r"(sysauth=[a-f0-9]+)", cookie_header)
                    if match:
                        self._cookie = match.group(1)
                        _LOGGER.debug("Deco session cookie updated")
                        break

                # Soms antwoordt de server met de verkeerde content-type
                try:
                    response_json = await response.json(content_type=None)
                except (TypeError, ValueError):
                    if mobile_usage_request or system_log_build_request:
                        raise UnexpectedApiException(
                            f"{private_label} response is malformed"
                        ) from None
                    raise
                if private_status_request and not isinstance(response_json, dict):
                    raise UnexpectedApiException(
                        f"{private_label} response is malformed"
                    )
                if "error_code" in response_json:
                    error_code = response_json.get("error_code")
                    if error_code == -5002 and authenticated_request:
                        self.clear_auth()
                        raise EmptyDataException(
                            f"{context} authenticated session expired (error_code=-5002)"
                        )
                    if error_code != 0 and error_code != "":
                        if private_status_request:
                            _LOGGER.debug("%s returned API error", context)
                        else:
                            _LOGGER.debug("Deco API response reported an error")
                        if private_status_request:
                            raise UnexpectedApiException(
                                f"{private_label} request was rejected"
                            ) from None
                        safe_code = error_code if type(error_code) is int else "unknown"
                        raise UnexpectedApiException(
                            f"Deco API request rejected (error_code={safe_code})"
                        )

                return response_json
        except asyncio.TimeoutError as err:
            _LOGGER.debug("Deco API request timed out")
            if mobile_usage_request or system_log_build_request:
                raise TimeoutException from None
            raise TimeoutException from err
        except aiohttp.ClientResponseError as err:
            if private_status_request:
                # aiohttp errors can contain a LuCI token in request_info.
                _LOGGER.debug("%s HTTP error: %d", private_label, err.status)
            elif err.status in (401, 403):
                # A status exception's request_info may include LuCI tokens.
                _LOGGER.debug("Deco API authentication HTTP error: %d", err.status)
            elif params.get("form") == "client_list" and 500 <= err.status < 600:
                # aiohttp exceptions can contain a LuCI session token in
                # request_info.real_url. Never interpolate these exceptions.
                _LOGGER.debug("Deco client-list server error: HTTP %d", err.status)
            else:
                # An aiohttp error may embed its URL and credentials.
                _LOGGER.error("Deco API HTTP error: %d", err.status)
            if err.status == 401:
                self.clear_auth()
                if mobile_usage_request or system_log_build_request:
                    # Use the shared bounded re-login path.
                    raise ForbiddenException(
                        f"{private_label} forbidden (HTTP 401)"
                    ) from None
                raise err
            if err.status == 403:
                self.clear_auth()
                # Raise after leaving except so the raw aiohttp exception is
                # not retained as the new exception's cause or context.
                forbidden_message = (
                    f"{private_label} forbidden (HTTP 403)"
                    if private_status_request
                    else "Deco API authentication forbidden (HTTP 403)"
                )
            elif mobile_usage_request or system_log_build_request:
                raise UnexpectedApiException(
                    f"{private_label} HTTP request failed"
                ) from None
            else:
                raise err
        except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError) as err:
            # Truncated responses and disconnects can be retried without
            # invalidating a previously authenticated session.
            _LOGGER.debug("Deco API incomplete response: %s", type(err).__name__)
            # Suppress raw aiohttp error context: it can contain tokens in
            # an automatically formatted Home Assistant traceback.
            raise TransientConnectionException(
                "Deco API response was incomplete"
            ) from None
        except aiohttp.ClientConnectorError as err:
            # Network failures do not prove authentication expired.
            if private_status_request:
                _LOGGER.debug(
                    "%s connection failed (%s)", private_label, type(err).__name__
                )
            else:
                _LOGGER.error("Deco API connection failed (%s)", type(err).__name__)
            if mobile_usage_request or system_log_build_request:
                raise UnexpectedApiException(
                    f"{private_label} connection failed"
                ) from None
            raise
        except aiohttp.ClientError as err:
            if private_status_request:
                _LOGGER.debug(
                    "%s transport failed (%s)", private_label, type(err).__name__
                )
            else:
                _LOGGER.error("Deco API transport failed (%s)", type(err).__name__)
            if mobile_usage_request or system_log_build_request:
                raise UnexpectedApiException(
                    f"{private_label} transport failed"
                ) from None
            raise

        if forbidden_message is not None:
            raise ForbiddenException(forbidden_message) from None

    def _encode_payload(self, payload: Any):
        data = self._encode_data(payload)
        sign = self._encode_sign(len(data))
        # Must URI encode data after calculating data length
        payload = f"sign={sign}&data={quote_plus(data)}"
        return payload

    def _encode_sign(self, data_len: int):
        if self._seq is None:
            self.clear_auth()
            message = "_seq is None"
            raise EmptyDataException(message)
        seq_with_data_len = self._seq + data_len
        auth_hash = (
            hashlib.md5(f"{self._username}{self._password}".encode()).digest().hex()
        )
        sign_text = (
            f"k={self._aes_key}&i={self._aes_iv}&h={auth_hash}&s={seq_with_data_len}"
        )
        sign = rsa_encrypt(self._sign_rsa_n, self._sign_rsa_e, sign_text.encode())
        return sign

    def _encode_data(self, payload: Any):
        payload_json = json.dumps(payload, separators=(",", ":"))

        data_encrypted = aes_encrypt(
            self._aes_key_bytes, self._aes_iv_bytes, payload_json.encode()
        )
        data = base64.b64encode(data_encrypted).decode()
        return data

    def clear_auth(self):
        _LOGGER.debug("clear_auth")
        self._seq = None
        self._stok = None
        self._cookie = None

    async def async_logout(self) -> None:
        """Best-effort router logout; always clear the local session."""
        if self._stok is None or self._cookie is None:
            self.clear_auth()
            return

        try:
            await self._async_post(
                "Logout",
                f"{self._host}/cgi-bin/luci/;stok={self._stok}/admin/system",
                params={"form": "logout"},
                data=self._encode_payload({"operation": "logout"}),
            )
        except Exception as err:
            # An offline router must not prevent Home Assistant from unloading.
            # Never include an upstream exception or session token in logs.
            _LOGGER.debug("Deco logout failed: %s", type(err).__name__)
        finally:
            self.clear_auth()

    def _check_authenticated_data_error_code(
        self, context: str, data: dict[str, Any]
    ) -> None:
        """Invalidate a rejected authenticated session and trigger one re-login."""
        if data.get("error_code") == -5002 or data.get("errorcode") == -5002:
            self.clear_auth()
            raise EmptyDataException(
                f"{context} authenticated session expired (error_code=-5002)"
            )
        check_data_error_code(context, data)

    def _decrypt_data(self, context: str, data: str):
        if data == "":
            self.clear_auth()
            message = f"{context} data is empty"
            raise EmptyDataException(message)

        try:
            data_decoded = base64.b64decode(data)
            data_decrypted = aes_decrypt(
                self._aes_key_bytes, self._aes_iv_bytes, data_decoded
            )
            # Remove the PKCS #7 padding
            num_padding_bytes = int(data_decrypted[-1])
            data_decrypted = data_decrypted[:-num_padding_bytes].decode()
            data_json = json.loads(data_decrypted)
            return data_json
        except Exception as err:
            if context in (
                "Get wireless status",
                "Get mobile data usage",
                SYSTEM_LOG_CONTEXT,
            ):
                private_label = (
                    "System log"
                    if context == SYSTEM_LOG_CONTEXT
                    else (
                        "Mobile data"
                        if context == "Get mobile data usage"
                        else "Wireless status"
                    )
                )
                _LOGGER.debug(
                    "%s response decoding failed (%s)",
                    private_label,
                    type(err).__name__,
                )
                raise UnexpectedApiException(
                    f"{private_label} response could not be decoded"
                ) from None
            _LOGGER.error("Deco API response decoding failed (%s)", type(err).__name__)
            raise

    async def _async_call_with_retry(
        self,
        func,
        *args,
        timeout_error_retries: int | None = None,
        transient_error_retries: int | None = None,
    ):
        """Bound timeout, incomplete-response and authentication retries."""
        max_timeout_retries = (
            self._timeout_error_retries
            if timeout_error_retries is None
            else timeout_error_retries
        )
        max_transient_retries = (
            self._timeout_error_retries
            if transient_error_retries is None
            else transient_error_retries
        )
        relogin_retried = False
        timeout_retries = 0
        transient_retries = 0
        while True:
            try:
                return await func(*args)
            except (EmptyDataException, ForbiddenException) as err:
                if relogin_retried:
                    # Reached max relogin retries
                    raise err
                relogin_retried = True
                _LOGGER.debug(
                    "Re-login and retry potential expired auth error: %s",
                    err,
                )
            except TimeoutException:
                if timeout_retries >= max_timeout_retries:
                    # Reached max retries
                    raise
                timeout_retries += 1
                _LOGGER.debug(
                    "Retry (%d of %d) timeout error",
                    timeout_retries,
                    max_timeout_retries,
                )
            except TransientConnectionException:
                if transient_retries >= max_transient_retries:
                    raise
                transient_retries += 1
                _LOGGER.debug(
                    "Retry (%d of %d) incomplete Deco API response",
                    transient_retries,
                    max_transient_retries,
                )
