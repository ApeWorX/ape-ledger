import pytest
from ape_ethereum.transactions import (
    AccessListTransaction,
    DynamicFeeTransaction,
    SetCodeTransaction,
    SharedBlobTransaction,
    StaticFeeTransaction,
)

from ape_ledger._eth_app import LedgerCancel, LedgerInvalid, LedgerLocked
from ape_ledger.accounts import LedgerAccount
from ape_ledger.exceptions import LedgerSigningError
from tests.test_accounts import TEST_TYPED_MESSAGE as TEST_TYPED

RECEIVER = "0x" + "33" * 20


@pytest.fixture
def account(mocker, tmp_path, mock_device):
    mocker.patch("ape_ledger.accounts.get_device", return_value=mock_device)
    path = tmp_path / "account.json"
    path.write_text('{"address": "0x' + "11" * 20 + '", "hdpath": "m/44\'/60\'/0\'/0/0"}')
    return LedgerAccount(account_file_path=path)


@pytest.mark.parametrize(
    ("txn", "match"),
    [
        (
            AccessListTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1),
            "EIP-2930 access-list \\(type 1\\)",
        ),
        (
            SharedBlobTransaction(chain_id=1, nonce=0, gas_limit=21000, receiver=RECEIVER),
            "EIP-4844 blob \\(type 3\\)",
        ),
        (
            SetCodeTransaction(chain_id=1, nonce=0, gas_limit=21000, receiver=RECEIVER),
            "EIP-7702 set-code \\(type 4\\)",
        ),
    ],
)
def test_unsupported_transaction_types_are_rejected(account, mock_device, txn, match):
    with pytest.raises(LedgerSigningError, match=match):
        account.sign_transaction(txn)

    mock_device.sign_transaction.assert_not_called()


@pytest.mark.parametrize(
    "txn",
    [
        StaticFeeTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1, receiver=RECEIVER),
        DynamicFeeTransaction(
            chain_id=1, nonce=0, gas_limit=21000, max_fee=10, max_priority_fee=1, receiver=RECEIVER
        ),
    ],
)
def test_supported_transaction_types_are_signed(account, mock_device, txn):
    assert account.sign_transaction(txn) is not None
    mock_device.sign_transaction.assert_called_once()


@pytest.mark.parametrize("method", ["sign_message", "sign_typed_data"])
def test_sign_message_returns_none_when_cancelled(account, mock_device, method):
    getattr(mock_device, method).side_effect = LedgerCancel(status=0x6985)
    msg = "hello" if method == "sign_message" else TEST_TYPED
    assert account.sign_message(msg) is None


@pytest.mark.parametrize("method", ["sign_message", "sign_typed_data"])
@pytest.mark.parametrize("error", [LedgerLocked(status=0x6B0C), LedgerInvalid(status=0x6A80)])
def test_sign_message_propagates_device_errors(account, mock_device, method, error):
    getattr(mock_device, method).side_effect = error
    msg = "hello" if method == "sign_message" else TEST_TYPED
    with pytest.raises(type(error)):
        account.sign_message(msg)


@pytest.mark.parametrize("error", [LedgerCancel(status=0x6985), LedgerLocked(status=0x6B0C)])
def test_sign_transaction_propagates_device_errors(account, mock_device, error):
    mock_device.sign_transaction.side_effect = error
    txn = StaticFeeTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1, receiver=RECEIVER)
    with pytest.raises(type(error)):
        account.sign_transaction(txn)
