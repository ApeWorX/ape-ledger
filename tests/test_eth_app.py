"""
Tests for the vendored Ethereum-app APDU encoding in :mod:`ape_ledger._eth_app`.

The APDU vectors in ``tests/data/apdu_vectors.json`` were generated from the cases below and
cross-checked byte-for-byte against both ledgereth 0.10.0 (the library this module replaces)
and the ``CommandBuilder`` in LedgerHQ/app-ethereum's reference Python client.

The ``FakeLedger`` transport emulates the device side of the protocol (re-assembling chunks
and signing with a software key the way app-ethereum does), so signatures can be compared
with eth-account's deterministic (RFC 6979) signatures for the same payloads.
"""

import json
import struct
from pathlib import Path

import pytest
import rlp  # type: ignore[import-untyped]
from ape_ethereum.transactions import (
    AccessListTransaction,
    DynamicFeeTransaction,
    StaticFeeTransaction,
)
from eth_account import Account
from eth_account.messages import SignableMessage, encode_defunct
from eth_keys import keys
from eth_utils import keccak, to_checksum_address

from ape_ledger import _eth_app as eth_app
from ape_ledger.accounts import LedgerAccount
from ape_ledger.exceptions import LedgerSigningError

VECTORS = json.loads(Path(__file__).parent.joinpath("data", "apdu_vectors.json").read_text())
PRIVATE_KEY = "0x" + "4c" * 32
SIGNER = Account.from_key(PRIVATE_KEY)
DEFAULT_PATH = "m/44'/60'/0'/0/0"
ADDR = bytes.fromhex("11" * 20)
AL_ADDR = bytes.fromhex("22" * 20)
SLOT_1 = "0x" + "00" * 31 + "01"
SLOT_2 = "0x" + "00" * 31 + "02"

CASES = {
    "get_address_0": ("get_address", {"path": "44'/60'/0'/0/0"}),
    "get_address_3": ("get_address", {"path": "44'/60'/3'/0/0"}),
    "personal_short": ("personal", {"path": "44'/60'/0'/0/0", "message": b"__TEST_MESSAGE__"}),
    "personal_long": (
        "personal",
        {"path": "44'/60'/1'/0/0", "message": bytes(range(256)) * 2 + b"tail"},
    ),
    "eip712_v0": (
        "eip712",
        {"path": "44'/60'/0'/0/0", "domain": keccak(b"domain"), "message": keccak(b"message")},
    ),
    "tx_legacy_mainnet": (
        "tx",
        {
            "path": "44'/60'/0'/0/0",
            "tx": {
                "nonce": 7,
                "gas": 21000,
                "amount": 10**18,
                "destination": ADDR,
                "data": b"",
                "chain_id": 1,
                "gas_price": 20 * 10**9,
            },
        },
    ),
    "tx_legacy_sepolia_chunked": (
        "tx",
        {
            "path": "44'/60'/0'/0/0",
            "tx": {
                "nonce": 0,
                "gas": 100000,
                "amount": 0,
                "destination": ADDR,
                "data": bytes(range(256)) + b"\x01" * 44,
                "chain_id": 11155111,
                "gas_price": 1,
            },
        },
    ),
    "tx_type2_chunked_access_list": (
        "tx",
        {
            "path": "44'/60'/2'/0/0",
            "tx": {
                "nonce": 1,
                "gas": 250000,
                "amount": 5,
                "destination": ADDR,
                "data": bytes(range(200)) * 3,
                "chain_id": 1,
                "max_fee_per_gas": 30 * 10**9,
                "max_priority_fee_per_gas": 2 * 10**9,
                "access_list": [(AL_ADDR, [SLOT_1, SLOT_2])],
            },
        },
    ),
    "tx_type2_deploy": (
        "tx",
        {
            "path": "44'/60'/0'/0/0",
            "tx": {
                "nonce": 0,
                "gas": 3000000,
                "amount": 0,
                "destination": b"",
                "data": bytes.fromhex("6080604052"),
                "chain_id": 137,
                "max_fee_per_gas": 100,
                "max_priority_fee_per_gas": 0,
            },
        },
    ),
}


def _build_apdus(kind: str, kw: dict) -> list[bytes]:
    if kind == "get_address":
        return [eth_app.get_address_apdu(kw["path"])]
    if kind == "personal":
        return eth_app.personal_sign_apdus(kw["path"], kw["message"])
    if kind == "eip712":
        return [eth_app.sign_eip712_hashed_apdu(kw["path"], kw["domain"], kw["message"])]

    _, payload = eth_app.serialize_unsigned_transaction(**kw["tx"])
    return eth_app.sign_transaction_apdus(kw["path"], payload)


class FakeLedger:
    """
    Software stand-in for app-ethereum, speaking APDUs through ``exchange_raw`` like
    ``ledgercomm.Transport`` does.
    """

    def __init__(self, private_key: str = PRIVATE_KEY, status: int = 0x9000):
        self.key = keys.PrivateKey(bytes.fromhex(private_key[2:]))
        self.status = status
        self.sent: list[bytes] = []
        self._buffer = b""

    def exchange_raw(self, apdu: bytes | str) -> tuple[int, bytes]:
        apdu = bytes.fromhex(apdu) if isinstance(apdu, str) else apdu
        self.sent.append(apdu)
        if self.status != 0x9000:
            return self.status, b""

        cla, ins, p1, p2, lc = apdu[:5]
        data = apdu[5:]
        assert cla == 0xE0
        assert lc == len(data)

        if ins == eth_app.Ins.GET_PUBLIC_ADDR:
            self._read_path(data)
            pub = b"\x04" + self.key.public_key.to_bytes()
            address = self.key.public_key.to_checksum_address()[2:].lower().encode()
            return 0x9000, bytes([len(pub)]) + pub + bytes([len(address)]) + address

        if ins == eth_app.Ins.EIP712_SIGN:
            assert p2 == eth_app.P2_EIP712_V0
            rest = self._read_path(data)
            assert len(rest) == 64
            return self._sign(keccak(b"\x19\x01" + rest), offset=27)

        self._buffer = data if p1 == eth_app.P1_FIRST_CHUNK else self._buffer + data
        if ins == eth_app.Ins.PERSONAL_SIGN:
            rest = self._read_path(self._buffer)
            (length,) = struct.unpack(">I", rest[:4])
            message = rest[4:]
            if len(message) < length:
                return 0x9000, b""

            prefix = b"\x19Ethereum Signed Message:\n" + str(length).encode()
            return self._sign(keccak(prefix + message), offset=27)

        if ins == eth_app.Ins.SIGN:
            tx = self._read_path(self._buffer)
            typed = tx[0] < 0x7F
            try:
                fields = rlp.decode(tx[1:] if typed else tx)
            except Exception:
                return 0x9000, b""  # Need more chunks.

            if typed:
                return self._sign(keccak(tx), offset=0)

            chain_id = int.from_bytes(fields[6], "big")
            while chain_id.bit_length() > 32:
                chain_id >>= 8

            return self._sign(keccak(tx), offset=chain_id * 2 + 35)

        return 0x6D00, b""

    @staticmethod
    def _read_path(data: bytes) -> bytes:
        depth = data[0]
        assert 0 < depth <= 10
        return data[1 + 4 * depth :]

    def _sign(self, msg_hash: bytes, offset: int) -> tuple[int, bytes]:
        sig = self.key.sign_msg_hash(msg_hash)
        v = (sig.v + offset) & 0xFF
        return 0x9000, bytes([v]) + sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("m/44'/60'/0'/0/0", "058000002c8000003c800000000000000000000000"),
        ("44'/60'/0'/0/0", "058000002c8000003c800000000000000000000000"),
        ("m/44'/60'/0'/0", "048000002c8000003c8000000000000000"),
        ("m/44'/60'/5'/0/1", "058000002c8000003c800000050000000000000001"),
        ("m/44h/60h/1h", "038000002c8000003c80000001"),
    ],
)
def test_encode_bip32_path(path, expected):
    assert eth_app.encode_bip32_path(path).hex() == expected


@pytest.mark.parametrize("path", ["m/" + "/".join(["0"] * 11), "m/44'/2147483648"])
def test_encode_bip32_path_invalid(path):
    with pytest.raises(ValueError):
        eth_app.encode_bip32_path(path)


@pytest.mark.parametrize("name", sorted(CASES))
def test_apdu_vectors(name):
    kind, kw = CASES[name]
    apdus = _build_apdus(kind, kw)
    assert [apdu.hex() for apdu in apdus] == VECTORS[name]
    # Every APDU fits in a short APDU, and chunks are flagged first / subsequent.
    for idx, apdu in enumerate(apdus):
        assert apdu[4] == len(apdu) - 5 <= 0xFF
        if kind in ("personal", "tx"):
            assert apdu[2] == (0x00 if idx == 0 else 0x80)


def test_access_list_storage_key_forms():
    base = CASES["tx_type2_chunked_access_list"][1]["tx"]
    expected = eth_app.serialize_unsigned_transaction(**base)
    as_ints = {**base, "access_list": [(AL_ADDR, [1, 2])]}
    as_dicts = {
        **base,
        "access_list": [
            {"address": to_checksum_address(AL_ADDR), "storageKeys": [SLOT_1, bytes(31) + b"\x02"]}
        ],
    }
    assert eth_app.serialize_unsigned_transaction(**as_ints) == expected
    assert eth_app.serialize_unsigned_transaction(**as_dicts) == expected


def test_serialize_rejects_legacy_access_list():
    tx = {**CASES["tx_legacy_mainnet"][1]["tx"], "access_list": [(AL_ADDR, [1])]}
    with pytest.raises(ValueError, match="type 2"):
        eth_app.serialize_unsigned_transaction(**tx)


@pytest.mark.parametrize(
    ("status", "error_cls"),
    [
        (0x6985, eth_app.LedgerCancel),
        (0x6982, eth_app.LedgerCancel),
        (0x6A80, eth_app.LedgerInvalid),
        (0x6B0C, eth_app.LedgerLocked),
        (0x5515, eth_app.LedgerLocked),
        (0x6D00, eth_app.LedgerAppNotOpened),
        (0x6E00, eth_app.LedgerAppNotOpened),
        (0x6501, eth_app.LedgerUnsupported),
        (0x6F00, eth_app.LedgerNotFound),
        (0x6A84, eth_app.LedgerError),
    ],
)
def test_status_word_errors(status, error_cls):
    app = eth_app.EthereumApp(FakeLedger(status=status))
    with pytest.raises(error_cls) as err:
        app.get_address(DEFAULT_PATH)

    assert err.value.status == status
    assert type(err.value) is error_cls


def test_get_address():
    fake = FakeLedger()
    assert eth_app.EthereumApp(fake).get_address(DEFAULT_PATH) == SIGNER.address
    assert fake.sent == [eth_app.get_address_apdu(DEFAULT_PATH)]


@pytest.mark.parametrize("message", [b"hello", b"\x00" * 1000, "unicode ✓".encode()])
def test_sign_personal_message(message):
    v, r, s = eth_app.EthereumApp(FakeLedger()).sign_personal_message(DEFAULT_PATH, message)
    expected = SIGNER.sign_message(encode_defunct(primitive=message))
    assert (v, r, s) == (expected.v, expected.r, expected.s)


def test_sign_typed_data_hashed():
    domain, message = keccak(b"domain"), keccak(b"message")
    v, r, s = eth_app.EthereumApp(FakeLedger()).sign_typed_data_hashed(
        DEFAULT_PATH, domain, message
    )
    expected = SIGNER.sign_message(SignableMessage(b"\x01", domain, message))
    assert (v, r, s) == (expected.v, expected.r, expected.s)


def _to_eth_account_params(tx: dict) -> dict:
    params = {
        "nonce": tx["nonce"],
        "gas": tx["gas"],
        "value": tx["amount"],
        "data": tx["data"],
        "chainId": tx["chain_id"],
    }
    if tx["destination"]:
        params["to"] = to_checksum_address(tx["destination"])
    if "gas_price" in tx:
        params["gasPrice"] = tx["gas_price"]
    else:
        params["maxFeePerGas"] = tx["max_fee_per_gas"]
        params["maxPriorityFeePerGas"] = tx["max_priority_fee_per_gas"]
        params["accessList"] = [
            {"address": to_checksum_address(address), "storageKeys": list(slots)}
            for address, slots in tx.get("access_list", [])
        ]
    return params


@pytest.mark.parametrize("name", sorted(n for n in CASES if n.startswith("tx_")))
@pytest.mark.parametrize("chain_id", [1, 137, 11155111, 2**40 + 7])
def test_sign_transaction_matches_eth_account(name, chain_id):
    tx = {**CASES[name][1]["tx"], "chain_id": chain_id}
    v, r, s = eth_app.EthereumApp(FakeLedger()).sign_transaction(DEFAULT_PATH, **tx)
    expected = SIGNER.sign_transaction(_to_eth_account_params(tx))
    assert (v, r, s) == (expected.v, expected.r, expected.s)


class TestLedgerAccountEndToEnd:
    """Drive ``LedgerAccount`` through the real client against the fake device."""

    @pytest.fixture
    def ledger_account(self, mocker, tmp_path):
        fake = FakeLedger()
        mocker.patch("ape_ledger.client.get_transport", return_value=fake)
        account_file = tmp_path / "e2e.json"
        account_file.write_text(json.dumps({"address": SIGNER.address, "hdpath": DEFAULT_PATH}))
        return LedgerAccount(account_file_path=account_file)

    def test_address(self, ledger_account):
        assert ledger_account._client.get_address() == SIGNER.address

    def test_sign_message(self, ledger_account):
        sig = ledger_account.sign_message("hello ape")
        assert sig is not None
        signable = encode_defunct(text="hello ape")
        assert Account.recover_message(signable, vrs=(sig.v, sig.r, sig.s)) == SIGNER.address

    @pytest.mark.parametrize(
        "txn",
        [
            StaticFeeTransaction(
                chain_id=11155111,
                nonce=3,
                gas_limit=21000,
                gas_price=10**9,
                receiver="0x" + "33" * 20,
                value=1,
            ),
            DynamicFeeTransaction(
                chain_id=1,
                nonce=4,
                gas_limit=60000,
                max_fee=10**10,
                max_priority_fee=10**9,
                receiver="0x" + "33" * 20,
                data=b"\x12\x34" * 200,
                access_list=[{"address": "0x" + "22" * 20, "storageKeys": [SLOT_1, SLOT_2]}],
            ),
            DynamicFeeTransaction(
                chain_id=137,
                nonce=0,
                gas_limit=10**6,
                max_fee=100,
                max_priority_fee=1,
                data=bytes.fromhex("6080604052"),
            ),
        ],
    )
    def test_sign_transaction(self, ledger_account, txn):
        signed = ledger_account.sign_transaction(txn.model_copy(deep=True))
        assert signed is not None
        assert Account.recover_transaction(signed.serialize_transaction()) == SIGNER.address

    def test_access_list_transaction_not_supported(self, ledger_account):
        txn = AccessListTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1)
        with pytest.raises(LedgerSigningError, match="EIP-2930"):
            ledger_account.sign_transaction(txn)
