import os

import pytest
from ape import accounts
from ape._cli import cli

pytestmark = pytest.mark.skipif(
    not os.environ.get("APE_LEDGER_SPECULOS"),
    reason="Set `APE_LEDGER_SPECULOS` to run against Speculos.",
)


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
