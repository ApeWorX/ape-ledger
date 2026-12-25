import os

import pytest
from ape import accounts
from ape._cli import cli
from ape_ethereum.transactions import (
    AccessListTransaction,
    DynamicFeeTransaction,
    StaticFeeTransaction,
)
from eth_account import Account
from eth_account.messages import encode_defunct

from ape_ledger.exceptions import LedgerSigningError

from .conftest import EXPECTED_APP_VERSION, SPECULOS_SEED

pytestmark = pytest.mark.skipif(
    not os.environ.get("APE_LEDGER_SPECULOS"),
    reason="Set `APE_LEDGER_SPECULOS` to run against Speculos.",
)

RECEIVER = "0x" + "33" * 20
SLOT_1 = "0x" + "00" * 31 + "01"
SLOT_2 = "0x" + "00" * 31 + "02"
ACCESS_LIST = [{"address": "0x" + "22" * 20, "storageKeys": [SLOT_1, SLOT_2]}]
CALLDATA = bytes.fromhex("a9059cbb") + bytes(12) + bytes.fromhex("33" * 20) + bytes(31) + b"\x01"


def _seed_address(index: int) -> str:
    Account.enable_unaudited_hdwallet_features()
    return Account.from_mnemonic(SPECULOS_SEED, account_path=f"m/44'/60'/{index}'/0/0").address


def _assert_signed_by(account, signed, approver):
    assert approver.approved, f"The device never showed an approval screen: {approver.seen}"
    assert signed is not None
    assert Account.recover_transaction(signed.serialize_transaction()) == account.address


def test_app_version(eth_app):
    _, version = eth_app.get_configuration()
    assert version == EXPECTED_APP_VERSION


@pytest.mark.parametrize("index", [0, 1, 7])
def test_address_derivation(index):
    assert accounts.load(f"emulator-{index}").address == _seed_address(index)


@pytest.mark.parametrize(
    "tx_type",
    (pytest.param(0, id="static-fee"), pytest.param(2, id="dynamic-fee")),
)
def test_sign_transaction(ledger_account, tx_type):
    receipt = ledger_account.transfer(accounts.test_accounts[1], 1, data=b"\x12\x34", type=tx_type)
    assert receipt.sender == ledger_account.address


@pytest.fixture
def added_alias():
    alias = "emulator-added"
    yield alias
    accounts.containers["ledger"].delete_account(alias)


def test_add(runner, added_alias):
    result = runner.invoke(cli, ("ledger", "add", added_alias), input="0\n")
    assert result.exit_code == 0, result.output
    assert accounts.load(added_alias).address == accounts.load("emulator-0").address


def test_sign_message(runner, ledger_account):
    result = runner.invoke(
        cli, ("ledger", "sign-message", ledger_account.alias, "Hello from Speculos")
    )
    assert result.exit_code == 0, result.output


def test_sign_message_eip712(ledger_account, typed_message):
    signature = ledger_account.sign_message(typed_message)
    assert ledger_account.check_signature(typed_message, signature)


@pytest.mark.parametrize("message", ["hello ape", "ape-ledger " * 30])
def test_sign_personal_message(ledger_account, approve_on_device, message):
    signature = ledger_account.sign_message(message)

    assert approve_on_device.approved, (
        f"The device never showed an approval screen: {approve_on_device.seen}"
    )
    assert signature is not None
    recovered = Account.recover_message(
        encode_defunct(text=message), vrs=(signature.v, signature.r, signature.s)
    )
    assert recovered == ledger_account.address


def test_reject_personal_message(reject_on_device):
    account = accounts.load("emulator-0")
    assert account.sign_message("please reject me") is None
    assert reject_on_device.rejected, (
        f"The device never showed a rejection screen: {reject_on_device.seen}"
    )


@pytest.mark.parametrize(
    "txn",
    [
        pytest.param(
            DynamicFeeTransaction(
                chain_id=1,
                nonce=5,
                gas_limit=30000,
                max_fee=10**10,
                max_priority_fee=10**9,
                receiver=RECEIVER,
                value=1,
                access_list=ACCESS_LIST,
            ),
            id="type2-access-list",
        ),
        pytest.param(
            StaticFeeTransaction(
                chain_id=11155111,
                nonce=9,
                gas_limit=21000,
                gas_price=10**9,
                receiver=RECEIVER,
                value=1,
            ),
            id="legacy-chain-11155111",
        ),
        pytest.param(
            StaticFeeTransaction(
                chain_id=137,
                nonce=9,
                gas_limit=21000,
                gas_price=10**9,
                receiver=RECEIVER,
                value=1,
            ),
            id="legacy-chain-137",
        ),
    ],
)
def test_sign_transaction_variants(ledger_account, approve_on_device, txn):
    signed = ledger_account.sign_transaction(txn.model_copy(deep=True))
    _assert_signed_by(ledger_account, signed, approve_on_device)


@pytest.mark.parametrize("kind", ["legacy", "type2", "type2-access-list", "deploy"])
def test_sign_transaction_with_calldata(ledger_account, approve_on_device, kind):
    common = {"chain_id": 1, "nonce": 6, "gas_limit": 90000, "receiver": RECEIVER, "data": CALLDATA}
    if kind == "legacy":
        txn = StaticFeeTransaction(gas_price=10**9, **common)
    elif kind == "type2":
        txn = DynamicFeeTransaction(max_fee=10**10, max_priority_fee=10**9, **common)
    elif kind == "type2-access-list":
        txn = DynamicFeeTransaction(
            max_fee=10**10, max_priority_fee=10**9, access_list=ACCESS_LIST, **common
        )
    else:  # Contract deployment; long enough to span several 255-byte APDU chunks.
        common.pop("receiver")
        common["data"] = bytes.fromhex("6080604052348015") * 100
        txn = DynamicFeeTransaction(max_fee=10**10, max_priority_fee=10**9, **common)

    signed = ledger_account.sign_transaction(txn)
    _assert_signed_by(ledger_account, signed, approve_on_device)


def test_access_list_transaction_is_rejected(ledger_account):
    txn = AccessListTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1)
    with pytest.raises(LedgerSigningError):
        ledger_account.sign_transaction(txn)
