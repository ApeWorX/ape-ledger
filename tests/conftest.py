import json
import os
import shutil
from pathlib import Path
from tempfile import mkdtemp

import ape
import pytest
from click.testing import CliRunner
from eip712.messages import EIP712Domain, EIP712Message
from eth_account.messages import encode_defunct
from eth_pydantic_types import HexBytes, abi
from pydantic import BaseModel

TEST_ALIAS = "TestAlias"
TEST_HD_PATH = "m/44'/60'/{x}'/0/0"


class Person(BaseModel):
    name: abi.string
    wallet: abi.address


class Mail(EIP712Message):
    eip712_domain = EIP712Domain(
        chainId=1,
        name="Ether Mail",
        verifyingContract="0xCcCCccccCCCCcCCCCCCcCcCccCcCCCcCcccccccC",
        version="1",
    )

    sender: Person
    receiver: Person


# NOTE: Ensure that we don't use local paths for these
DATA_FOLDER = Path(mkdtemp()).resolve()
ape.config.DATA_FOLDER = DATA_FOLDER


@pytest.fixture(autouse=True, scope="session")
def clean_data_folder():
    yield  # Run all tests
    shutil.rmtree(DATA_FOLDER, ignore_errors=True)


@pytest.fixture
def hd_path():
    return TEST_HD_PATH


@pytest.fixture
def alias():
    return TEST_ALIAS


@pytest.fixture
def test_accounts():
    return ape.accounts.test_accounts


@pytest.fixture
def account_addresses(test_accounts):
    return [a.address for a in test_accounts]


@pytest.fixture
def account_0(test_accounts):
    return test_accounts[0]


@pytest.fixture
def account_1(test_accounts):
    return test_accounts[0]


@pytest.fixture
def address(account_addresses):
    return account_addresses[0]


@pytest.fixture(autouse=True)
def connection():
    with ape.networks.ethereum.local.use_provider("test") as provider:
        yield provider


@pytest.fixture
def msg_signature(account_0):
    msg = encode_defunct(text="__TEST_MESSAGE__")
    sig = account_0.sign_message(msg)
    return (
        sig.v,
        int(HexBytes(sig.r).hex(), 16),
        int(HexBytes(sig.s).hex(), 16),
    )


@pytest.fixture
def receipt(account_0, account_1):
    return account_0.transfer(account_1, "1 gwei")


@pytest.fixture
def tx_signature(receipt):
    return (
        receipt.signature.v,
        int(HexBytes(receipt.signature.r).hex(), 16),
        int(HexBytes(receipt.signature.s).hex(), 16),
    )


@pytest.fixture(autouse=True)
def mock_device(mocker, hd_path, account_addresses, msg_signature, tx_signature):
    device = mocker.MagicMock()
    device._account = hd_path
    device.get_address.side_effect = lambda *args, **kwargs: (
        account_addresses[args[0]] if args else account_addresses[0]
    )
    device.sign_message.side_effect = lambda *args, **kwargs: msg_signature
    device.sign_typed_data.side_effect = lambda *args, **kwargs: msg_signature
    device.sign_transaction.side_effect = lambda *args, **kwargs: tx_signature
    return device


@pytest.fixture
def mock_container(mocker):
    return mocker.MagicMock()


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def assert_account(address):
    def fn(account_path: Path, expected_address=None, expected_hdpath="m/44'/60'/0'/0/0"):
        expected_address = expected_address or address
        assert account_path.is_file(), "Account file missing."
        account_data = json.loads(account_path.read_text())
        assert account_data["address"] == expected_address
        assert account_data["hdpath"] == expected_hdpath

    return fn


@pytest.fixture
def device_factory(mocker, mock_device):
    def fn(module):
        patch = mocker.patch(f"ape_ledger.{module}.get_device")
        patch.return_value = mock_device

    return fn


@pytest.fixture
def emulator_address(mocker):
    from ape_ledger.client import SPECULOS_ENV_VAR

    emulator_address = "127.0.0.1:9999"
    mocker.patch.dict(os.environ, {SPECULOS_ENV_VAR: emulator_address})
    return emulator_address


@pytest.fixture(scope="session")
def typed_message():
    sender = Person(name="Alice", wallet="0xCD2a3d9F938E13CD947Ec05AbC7FE734Df8DD826")  # type: ignore
    receiver = Person(name="Bob", wallet="0xB0B0b0b0b0b0B000000000000000000000000000")  # type: ignore
    return Mail(sender=sender, receiver=receiver)  # type: ignore
