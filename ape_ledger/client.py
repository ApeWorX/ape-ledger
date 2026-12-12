import atexit
import contextlib
import os
from typing import TYPE_CHECKING, Any

import hid  # type: ignore[import-not-found]
from ape.logging import LogLevel, logger
from ledgercomm import Transport  # type: ignore[import-untyped]

from ape_ledger._eth_app import EthereumApp, LedgerError
from ape_ledger.exceptions import LedgerAccountException

if TYPE_CHECKING:
    from ape_ledger.hdpath import HDAccountPath


LEDGER_VENDOR_ID = 0x2C97

# Set to "host:port" (e.g. "127.0.0.1:9999") to talk to a Speculos emulator over TCP
# instead of a USB (HID) device. Intended for development and testing only.
SPECULOS_ENV_VAR = "APE_LEDGER_SPECULOS"


class DeviceFactory:
    device_map: dict[str, "LedgerDeviceClient"] = {}

    def create_device(self, account: "HDAccountPath"):
        if account.path in self.device_map:
            return self.device_map[account.path]

        device = LedgerDeviceClient(account)
        self.device_map[account.path] = device
        return device


def _ledger_is_connected() -> bool:
    try:
        return any(d.get("vendor_id") == LEDGER_VENDOR_ID for d in hid.enumerate(0, 0))
    except OSError:
        # Some platforms raise on enumeration when permissions are missing.
        return False


def _open_failed_message() -> str:
    if _ledger_is_connected():
        return (
            "Detected a Ledger device but could not open it. Common causes:\n"
            "  - Ledger Live (or another app) is connected to the device. Quit it and retry.\n"
            "  - The device is locked. Unlock it with your PIN.\n"
            "  - The Ethereum app is not open on the device. Open it and retry.\n"
        )
    return (
        "No Ledger device detected. Plug in the device, unlock it, "
        "and open the Ethereum app, then retry."
    )


_transport_cache: Any | None = None


def _close_cached_transport() -> None:
    global _transport_cache
    if _transport_cache is not None:
        logger.info("Closing device.")
        with contextlib.suppress(Exception):
            _transport_cache.close()
        _transport_cache = None


def _open_transport(debug: bool = False) -> Any:
    if speculos := os.environ.get(SPECULOS_ENV_VAR):
        host, _, port = speculos.rpartition(":")
        return Transport(
            interface="tcp", server=host or "127.0.0.1", port=int(port or 9999), debug=debug
        )

    return Transport(interface="hid", debug=debug)


def get_transport(debug: bool = False) -> Any:
    # The HID handle must be shared across all LedgerDeviceClient instances:
    # hidapi only allows one open handle per device, so opening a second
    # transport while the first is still alive raises "open failed".
    global _transport_cache
    if _transport_cache is not None:
        return _transport_cache

    try:
        _transport_cache = _open_transport(debug=debug)
    except LedgerError as err:
        raise LedgerAccountException(f"Failed to communicate with Ledger: {err}") from err
    except Exception as err:
        if speculos := os.environ.get(SPECULOS_ENV_VAR):
            raise LedgerAccountException(
                f"Could not connect to Speculos at '{speculos}' ({SPECULOS_ENV_VAR})."
            ) from err

        # ledgercomm raises CannotFindDeviceError (no device), HIDAPINotInstalledError,
        # OSError (device busy / permissions) or ConnectionError (Speculos not running).
        raise LedgerAccountException(_open_failed_message()) from err

    atexit.register(_close_cached_transport)
    return _transport_cache


class LedgerDeviceClient:
    def __init__(self, account: "HDAccountPath"):
        self._account = account.path

    @property
    def app(self) -> EthereumApp:
        return EthereumApp(get_transport(debug=logger.level <= LogLevel.DEBUG))

    def get_address(self) -> str:
        return self.app.get_address(self._account)

    def sign_message(self, text: bytes) -> tuple[int, int, int]:
        return self.app.sign_personal_message(self._account, text)

    def sign_typed_data(self, domain_hash: bytes, message_hash: bytes) -> tuple[int, int, int]:
        return self.app.sign_typed_data_hashed(self._account, domain_hash, message_hash)

    def sign_transaction(self, txn: dict) -> tuple[int, int, int]:
        return self.app.sign_transaction(self._account, **txn)


_device_factory = DeviceFactory()


def get_device(account: "HDAccountPath") -> LedgerDeviceClient:
    return _device_factory.create_device(account)
