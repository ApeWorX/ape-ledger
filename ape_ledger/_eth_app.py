"""
Minimal client for Ledger's Ethereum app (app-ethereum), speaking raw APDUs.

This module replaces the parts of `ledgereth <https://github.com/mikeshultz/ledger-eth-lib>`__
that ape-ledger used. APDU framing follows LedgerHQ/app-ethereum ``doc/apdu.md`` and the
reference Python client in ``client/src/ledger_app_clients/ethereum`` of that repository.
The device transport itself is provided by Ledger's ``ledgercomm`` package (HID or Speculos
TCP); this module only builds command payloads and parses responses, so any object with an
``exchange_raw(apdu: bytes) -> tuple[int, bytes]`` method can be used as the transport.

Portions of this module (BIP32 path packing, payload chunking, status-word to exception
mapping and transaction payload layout) are adapted from ledgereth 0.10.0:

    The MIT License (MIT)

    Copyright (c) 2020 Mike Shultz

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
"""

import struct
from collections.abc import Iterator, Sequence
from enum import IntEnum
from typing import Any, Protocol

import rlp  # type: ignore[import-untyped]
from eth_utils import to_bytes, to_checksum_address

CLA = 0xE0
MAX_CHUNK_SIZE = 0xFF  # Lc is a single byte
SIGNATURE_LENGTH = 65  # v (1) + r (32) + s (32)
DEFAULT_CHAIN_ID = 1


class Ins(IntEnum):
    """Instruction codes used by ape-ledger (see app-ethereum ``doc/apdu.md``)."""

    GET_PUBLIC_ADDR = 0x02
    SIGN = 0x04
    GET_APP_CONFIGURATION = 0x06
    PERSONAL_SIGN = 0x08
    EIP712_SIGN = 0x0C


P1_FIRST_CHUNK = 0x00
P1_SUBSEQUENT_CHUNK = 0x80
P2_SIGN_PROCESS_AND_START = 0x00
P2_EIP712_V0 = 0x00


# --- Errors -----------------------------------------------------------------------------


class StatusWord(IntEnum):
    """Status words returned by the Ledger device / Ethereum app."""

    OK = 0x9000
    TX_TYPE_UNSUPPORTED = 0x6501
    OUTPUT_BUFFER_TOO_SMALL = 0x6502
    PLUGIN_ERROR = 0x6503
    INT_CONVERSION_ERROR = 0x6504
    INCORRECT_LENGTH = 0x6700
    APP_SLEEP = 0x6804
    EXCEPTION_OVERFLOW = 0x6807
    COMMAND_INCOMPATIBLE = 0x6980
    SECURITY_STATUS_NOT_SATISFIED = 0x6982
    APDU_SIZE_MISMATCH = 0x6983
    PLUGIN_NOT_PRESENT = 0x6984
    CONDITION_NOT_SATISFIED = 0x6985  # Most commonly: user rejected on device.
    INVALID_DATA = 0x6A80
    INCORRECT_P1_P2 = 0x6A86
    INVALID_P1_P2 = 0x6B00
    DEVICE_LOCKED = 0x6B0C
    INS_NOT_SUPPORTED = 0x6D00
    APP_NOT_FOUND = 0x6D02
    CLA_NOT_SUPPORTED = 0x6E00
    UNKNOWN = 0x6F00
    LOCKED_DEVICE = 0x5515


class LedgerError(Exception):
    """An error returned by (or while talking to) the Ledger device."""

    message = "Unexpected Ledger error"

    def __init__(self, message: str | None = None, status: int | None = None):
        self.status = status
        super().__init__(message or self.message)


class LedgerNotFound(LedgerError):
    message = "Unable to find Ledger device"


class LedgerLocked(LedgerError):
    message = "Ledger appears to be locked"


class LedgerAppNotOpened(LedgerError):
    message = "Expected Ledger Ethereum app not open"


class LedgerCancel(LedgerError):
    message = "Action cancelled by the user"


class LedgerInvalidAPDU(LedgerError):
    message = "Internal error. Invalid data unit sent to ledger."


class LedgerInvalid(LedgerError):
    message = 'Invalid data sent to ledger or "blind signing" is not enabled'


class LedgerUnsupported(LedgerError):
    message = "Operation not supported by the installed Ethereum app version"


_STATUS_EXCEPTIONS: dict[int, type[LedgerError]] = {
    StatusWord.UNKNOWN: LedgerNotFound,
    StatusWord.DEVICE_LOCKED: LedgerLocked,
    StatusWord.LOCKED_DEVICE: LedgerLocked,
    StatusWord.APP_SLEEP: LedgerAppNotOpened,
    StatusWord.INS_NOT_SUPPORTED: LedgerAppNotOpened,
    StatusWord.APP_NOT_FOUND: LedgerAppNotOpened,
    StatusWord.CLA_NOT_SUPPORTED: LedgerAppNotOpened,
    StatusWord.SECURITY_STATUS_NOT_SATISFIED: LedgerCancel,
    StatusWord.CONDITION_NOT_SATISFIED: LedgerCancel,
    StatusWord.APDU_SIZE_MISMATCH: LedgerInvalidAPDU,
    StatusWord.INCORRECT_LENGTH: LedgerInvalidAPDU,
    StatusWord.INVALID_DATA: LedgerInvalid,
    StatusWord.TX_TYPE_UNSUPPORTED: LedgerUnsupported,
    StatusWord.INVALID_P1_P2: LedgerUnsupported,
}


def error_for_status(status: int) -> LedgerError:
    """Translate a non-success status word into a :class:`LedgerError`."""
    error_cls = _STATUS_EXCEPTIONS.get(status)
    if error_cls is not None:
        return error_cls(status=status)

    try:
        name = StatusWord(status).name
    except ValueError:
        name = "UNKNOWN"

    return LedgerError(f"Unexpected error: {status:#06x} {name}", status=status)


# --- Encoding helpers -------------------------------------------------------------------


def encode_bip32_path(path: str) -> bytes:
    """
    Pack a BIP-32 path (``m/44'/60'/0'/0/0`` or ``44'/60'/0'/0/0``) as expected by the app:
    the number of derivations (1 byte) followed by each index as a big-endian ``uint32``.
    """
    path = path.strip()
    if path == "m":
        path = ""
    elif path.startswith("m/"):
        path = path[2:]

    elements = [e for e in path.split("/") if e]
    if len(elements) > 10:
        raise ValueError("BIP-32 path may contain at most 10 derivations.")

    result = bytes([len(elements)])
    for element in elements:
        hardened = element.endswith(("'", "h"))
        index = int(element.rstrip("'h"))
        if not 0 <= index < 0x80000000:
            raise ValueError(f"Invalid BIP-32 index '{element}'.")

        result += struct.pack(">I", (0x80000000 | index) if hardened else index)

    return result


def chunk_payload(payload: bytes, chunk_size: int = MAX_CHUNK_SIZE) -> Iterator[bytes]:
    """Split ``payload`` into ``chunk_size`` pieces (always yields at least one chunk)."""
    if not payload:
        yield b""
        return

    for offset in range(0, len(payload), chunk_size):
        yield payload[offset : offset + chunk_size]


def build_apdu(ins: int, p1: int = 0, p2: int = 0, data: bytes = b"") -> bytes:
    """Serialize a short (Lc <= 255) ISO-7816 command APDU for the Ethereum app."""
    if len(data) > MAX_CHUNK_SIZE:
        raise ValueError("APDU data must not exceed 255 bytes.")

    return bytes([CLA, ins, p1, p2, len(data)]) + data


def _chunked_apdus(ins: int, payload: bytes, p2: int = 0) -> list[bytes]:
    return [
        build_apdu(ins, P1_FIRST_CHUNK if idx == 0 else P1_SUBSEQUENT_CHUNK, p2, chunk)
        for idx, chunk in enumerate(chunk_payload(payload))
    ]


def get_app_configuration_apdu() -> bytes:
    return build_apdu(Ins.GET_APP_CONFIGURATION)


def get_address_apdu(path: str, display: bool = False, chain_code: bool = False) -> bytes:
    return build_apdu(Ins.GET_PUBLIC_ADDR, int(display), int(chain_code), encode_bip32_path(path))


def sign_transaction_apdus(path: str, unsigned_tx: bytes) -> list[bytes]:
    """
    APDUs for SIGN ETH TRANSACTION: the BIP-32 path followed by the (typed-envelope prefixed)
    RLP of the unsigned transaction, streamed in 255-byte chunks.
    """
    payload = encode_bip32_path(path) + unsigned_tx
    return _chunked_apdus(Ins.SIGN, payload, p2=P2_SIGN_PROCESS_AND_START)


def personal_sign_apdus(path: str, message: bytes) -> list[bytes]:
    """APDUs for SIGN ETH PERSONAL MESSAGE (EIP-191 version ``0x45``)."""
    payload = encode_bip32_path(path) + struct.pack(">I", len(message)) + message
    return _chunked_apdus(Ins.PERSONAL_SIGN, payload)


def sign_eip712_hashed_apdu(path: str, domain_hash: bytes, message_hash: bytes) -> bytes:
    """APDU for SIGN ETH EIP 712 in "V0" mode (pre-hashed domain separator + struct hash)."""
    if len(domain_hash) != 32 or len(message_hash) != 32:
        raise ValueError("EIP-712 domain and message hashes must each be 32 bytes.")

    payload = encode_bip32_path(path) + domain_hash + message_hash
    return build_apdu(Ins.EIP712_SIGN, 0x00, P2_EIP712_V0, payload)


# --- Response parsing -------------------------------------------------------------------


def parse_address_response(data: bytes) -> tuple[bytes, str]:
    """Parse a GET ETH PUBLIC ADDRESS response into ``(public_key, checksum_address)``."""
    try:
        pk_len = data[0]
        public_key = data[1 : 1 + pk_len]
        offset = 1 + pk_len
        addr_len = data[offset]
        addr_ascii = data[offset + 1 : offset + 1 + addr_len]
        if len(addr_ascii) != addr_len or addr_len != 40:
            raise ValueError("Unexpected address length")

        return bytes(public_key), to_checksum_address("0x" + addr_ascii.decode("ascii"))

    except (IndexError, ValueError, UnicodeDecodeError) as err:
        raise LedgerError(f"Invalid address response from Ledger: {data.hex()}") from err


def parse_signature_response(data: bytes) -> tuple[int, int, int]:
    """Parse a 65-byte ``v || r || s`` signature response."""
    if len(data) < SIGNATURE_LENGTH:
        raise LedgerError(f"Invalid signature response from Ledger: {data.hex()}")

    v = data[0]
    r = int.from_bytes(data[1:33], "big")
    s = int.from_bytes(data[33:65], "big")
    return v, r, s


def parse_app_configuration(data: bytes) -> tuple[int, str]:
    """Parse GET APP CONFIGURATION into ``(flags, "major.minor.patch")``."""
    if len(data) < 4:
        raise LedgerError(f"Invalid configuration response from Ledger: {data.hex()}")

    return data[0], f"{data[1]}.{data[2]}.{data[3]}"


def legacy_v_from_device(device_v: int, chain_id: int) -> int:
    """
    Reconstruct the full EIP-155 ``v`` of a legacy transaction.

    The app returns ``v`` as a single byte, which overflows for most chain IDs. Mirrors
    ``recover_transaction`` in app-ethereum's Python client.
    """
    truncated_chain_id = chain_id
    while truncated_chain_id.bit_length() > 32:
        truncated_chain_id >>= 8

    target = truncated_chain_id * 2 + 35
    if (target & 0xFF) == device_v:
        parity = 0
    elif ((target + 1) & 0xFF) == device_v:
        parity = 1
    else:
        raise LedgerError(f"Unexpected v value {device_v} for chain ID {chain_id}.")

    return chain_id * 2 + 35 + parity


# --- Transaction serialization ----------------------------------------------------------


def _to_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value, 16) if value.startswith(("0x", "0X")) else int(value)
    return int.from_bytes(bytes(value), "big")


def _to_raw_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, str):
        return to_bytes(hexstr=value)
    return bytes(value)


def _encode_storage_key(key: Any) -> bytes:
    raw = _to_int(key).to_bytes(32, "big") if isinstance(key, int) else _to_raw_bytes(key)
    if len(raw) != 32:
        raise ValueError("Access list storage keys must be 32 bytes.")

    return raw


def _encode_access_list(access_list: Sequence | None) -> list[list]:
    encoded: list[list] = []
    for item in access_list or []:
        if isinstance(item, dict):
            address = item["address"]
            keys = item.get("storage_keys") or item.get("storageKeys") or []
        else:
            address, keys = item

        address_bytes = _to_raw_bytes(address)
        if len(address_bytes) != 20:
            raise ValueError("Access list addresses must be 20 bytes.")

        encoded.append([address_bytes, [_encode_storage_key(k) for k in keys]])

    return encoded


def serialize_unsigned_transaction(
    *,
    nonce: int,
    gas: int,
    amount: int,
    destination: bytes,
    data: bytes = b"",
    chain_id: int | None = DEFAULT_CHAIN_ID,
    gas_price: int | None = None,
    max_fee_per_gas: int | None = None,
    max_priority_fee_per_gas: int | None = None,
    access_list: Sequence | None = None,
) -> tuple[int, bytes]:
    """
    Serialize an unsigned transaction the way the Ethereum app expects it, returning
    ``(tx_type, payload)``.

    * Legacy (type 0): ``rlp([nonce, gasPrice, gas, to, value, data, chainId, 0, 0])``
      (the EIP-155 signing payload).
    * EIP-1559 (type 2): ``0x02 || rlp([chainId, nonce, maxPriorityFeePerGas,
      maxFeePerGas, gas, to, value, data, accessList])``.

    The keyword names match the dictionary ape-ledger previously passed to
    ``ledgereth.transactions.create_transaction``.
    """
    chain_id = DEFAULT_CHAIN_ID if chain_id is None else chain_id
    to = _to_raw_bytes(destination)
    if len(to) not in (0, 20):
        raise ValueError("Transaction destination must be empty or 20 bytes.")

    data_bytes = _to_raw_bytes(data)

    if max_fee_per_gas is not None:
        if gas_price:
            raise ValueError("gas_price is incompatible with max_fee_per_gas.")
        if max_priority_fee_per_gas is None:
            raise ValueError("max_priority_fee_per_gas is required with max_fee_per_gas.")

        fields = [
            chain_id,
            nonce,
            max_priority_fee_per_gas,
            max_fee_per_gas,
            gas,
            to,
            amount,
            data_bytes,
            _encode_access_list(access_list),
        ]
        return 2, b"\x02" + rlp.encode(fields)

    if access_list:
        # app-ethereum documents support for legacy, type-2 and type-4 transactions only.
        raise ValueError("Access lists require an EIP-1559 (type 2) transaction.")

    fields = [nonce, gas_price or 0, gas, to, amount, data_bytes, chain_id, 0, 0]
    return 0, rlp.encode(fields)


# --- App client -------------------------------------------------------------------------


class Transport(Protocol):
    def exchange_raw(self, apdu: bytes | str) -> tuple[int, bytes]: ...


class EthereumApp:
    """Speak to Ledger's Ethereum app over a ``ledgercomm``-compatible transport."""

    def __init__(self, transport: Transport):
        self.transport = transport

    def exchange(self, apdu: bytes) -> bytes:
        status, data = self.transport.exchange_raw(apdu)
        if status != StatusWord.OK:
            raise error_for_status(status)

        return bytes(data)

    def _exchange_all(self, apdus: list[bytes]) -> bytes:
        response = b""
        for apdu in apdus:
            response = self.exchange(apdu)

        return response

    def get_configuration(self) -> tuple[int, str]:
        return parse_app_configuration(self.exchange(get_app_configuration_apdu()))

    def get_address(self, path: str, display: bool = False) -> str:
        _, address = parse_address_response(self.exchange(get_address_apdu(path, display)))
        return address

    def sign_personal_message(self, path: str, message: bytes) -> tuple[int, int, int]:
        return parse_signature_response(self._exchange_all(personal_sign_apdus(path, message)))

    def sign_typed_data_hashed(
        self, path: str, domain_hash: bytes, message_hash: bytes
    ) -> tuple[int, int, int]:
        apdu = sign_eip712_hashed_apdu(path, domain_hash, message_hash)
        return parse_signature_response(self.exchange(apdu))

    def sign_transaction(self, path: str, **tx: Any) -> tuple[int, int, int]:
        """
        Sign a transaction. Returns ``(v, r, s)`` where ``v`` is the full EIP-155 value for
        legacy transactions and the y-parity (0/1) for typed transactions.
        """
        tx_type, payload = serialize_unsigned_transaction(**tx)
        v, r, s = parse_signature_response(
            self._exchange_all(sign_transaction_apdus(path, payload))
        )
        if tx_type == 0:
            chain_id = tx.get("chain_id")
            v = legacy_v_from_device(v, DEFAULT_CHAIN_ID if chain_id is None else chain_id)

        return v, r, s
