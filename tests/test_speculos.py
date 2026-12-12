"""
End-to-end tests against Ledger's Speculos emulator running the real Ethereum app.

Skipped unless `APE_LEDGER_SPECULOS` (``host:port`` of Speculos' APDU server) is set. The
Speculos REST API is used to press the emulated device's buttons: `APE_LEDGER_SPECULOS_API`
is its base URL (default ``http://127.0.0.1:5000``).

CI starts Speculos with a pinned app-ethereum release and Speculos' default test seed, see
``.github/workflows/test.yaml``. To run locally::

    docker run --rm --network host -v "$PWD/apps:/speculos/apps:ro" \
        ghcr.io/ledgerhq/speculos --model nanox --display headless \
        --apdu-port 9999 --api-port 5000 --seed "$SPECULOS_SEED" apps/app.elf
    APE_LEDGER_SPECULOS=127.0.0.1:9999 ape test tests/test_speculos.py -m speculos -s

The emulated device is a Nano (button) model; the approval helper below follows the same screen
text patterns as app-ethereum's own ragger tests.
"""

import json
import os
import re
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager

import pytest
from ape_ethereum.transactions import DynamicFeeTransaction, StaticFeeTransaction
from eip712.messages import EIP712Domain, EIP712Message
from eth_account import Account
from eth_account.messages import encode_defunct
from pydantic import BaseModel

from ape_ledger import client as ledger_client
from ape_ledger._eth_app import EthereumApp
from ape_ledger.accounts import LedgerAccount
from ape_ledger.exceptions import LedgerSigningError

pytestmark = [
    pytest.mark.speculos,
    pytest.mark.skipif(
        not os.environ.get("APE_LEDGER_SPECULOS"), reason="APE_LEDGER_SPECULOS is not set"
    ),
]

API_URL = os.environ.get("APE_LEDGER_SPECULOS_API", "http://127.0.0.1:5000")
# Speculos' built-in default seed, also the one app-ethereum's own tests use.
SPECULOS_SEED = os.environ.get(
    "SPECULOS_SEED",
    "glory promote mansion idle axis finger extra february uncover one trip resource lawn "
    "turtle enact monster seven myth punch hobby comfort wild raise skin",
)
EXPECTED_APP_VERSION = os.environ.get("SPECULOS_APP_VERSION")
DEFAULT_PATH = "m/44'/60'/0'/0/0"
EXPECTED_ADDRESS = "0xDad77910DbDFdE764fC21FCD4E74D71bBACA6D8D"
RECEIVER = "0x" + "33" * 20
SLOT_1 = "0x" + "00" * 31 + "01"
SLOT_2 = "0x" + "00" * 31 + "02"

# Same patterns as ragger's NavigateWithScenario: the last screen of a review flow.
APPROVE_LINE = re.compile(
    r"^(Accept risk( and sign.*)?|Accept|Approve|Sign( (transaction|message|operation))?|Confirm)$"
)


def _emit(text: str) -> None:
    sys.stderr.write(text + "\n")


# "Blind signing ahead / To accept risk, press both buttons" warning page.
RISK_LINE = re.compile(r"both buttons", re.IGNORECASE)
# Idle / result screens: never press anything on those.
IDLE_LINE = re.compile(r"(app is ready|signed)$", re.IGNORECASE)


class SpeculosApi:
    def __init__(self, url: str = API_URL):
        self.url = url.rstrip("/")

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.url}{path}",
            method=method,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read()

        return json.loads(body) if body else {}

    def screen(self) -> list[str]:
        events = self.call("GET", "/events?currentscreenonly=true").get("events", [])
        return [e["text"] for e in events if e.get("text")]

    def press(self, button: str) -> None:
        self.call("POST", f"/button/{button}", {"action": "press-and-release"})


class Approver(threading.Thread):
    """Clicks through the review screens of a request until the approve screen shows up."""

    def __init__(self, api: SpeculosApi):
        super().__init__(daemon=True)
        self.api = api
        self.stop_event = threading.Event()
        self.log: list[str] = []
        self.approved = False

    def run(self):
        last: tuple[str, ...] | None = None
        last_press = 0.0
        while not self.stop_event.is_set():
            try:
                screen = tuple(self.api.screen())
                idle = any(IDLE_LINE.search(line) for line in screen)
                if screen and not idle and (screen != last or time.monotonic() - last_press > 3):
                    # NOTE: Long titles wrap over several events ("Accept risk and ", "sign ...").
                    joined = " ".join(" ".join(screen).split())
                    approve = bool(
                        APPROVE_LINE.match(joined)
                        or RISK_LINE.search(joined)
                        or any(APPROVE_LINE.match(line) for line in screen)
                    )
                    self.log.append(f"{'BOTH ' if approve else 'RIGHT'} <- {list(screen)}")
                    self.api.press("both" if approve else "right")
                    self.approved = self.approved or approve
                    last, last_press = screen, time.monotonic()

            except OSError as err:
                self.log.append(f"api error: {err}")

            self.stop_event.wait(0.3)


@contextmanager
def approving(api: SpeculosApi):
    # Make sure the previous request is over and the device is back on its home screen.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not any("app is ready" in ln for ln in api.screen()):
        time.sleep(0.3)

    approver = Approver(api)
    approver.start()
    try:
        yield approver
    except BaseException:
        try:
            screen = api.screen()
        except OSError as err:
            screen = [f"<screen unavailable: {err}>"]

        try:
            history = [
                (e.get("text"), e.get("x"), e.get("y"))
                for e in api.call("GET", "/events").get("events", [])[-40:]
            ]
        except OSError:
            history = []

        _emit(
            "\n".join(
                [
                    "--- approver log ---",
                    *approver.log,
                    f"--- screen now: {screen}",
                    f"--- last events: {history}",
                ]
            )
        )
        raise
    finally:
        approver.stop_event.set()
        approver.join(timeout=5)


def _wait_for_screen(api: SpeculosApi, previous: list[str], timeout: float = 10) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = api.screen()
        if current and current != previous:
            return current

        time.sleep(0.2)

    return previous


def _click(api: SpeculosApi, button: str, log: list[str]) -> None:
    before = api.screen()
    api.press(button)
    after = _wait_for_screen(api, before)
    log.append(f"{button:5} {before} -> {after}")


def _enable_blind_signing(api: SpeculosApi, app: EthereumApp) -> None:
    """
    Toggle "Blind signing" in the Nano settings menu.

    The navigation follows the screen text instead of fixed click counts, and never confirms
    anything on the "Quit app" screen.
    """
    flags, _ = app.get_configuration()
    if flags & 0x01:
        return

    log: list[str] = []

    def lines() -> list[str]:
        return api.screen()

    def click(button: str) -> list[str]:
        if button == "both" and any("Quit" in line for line in lines()):
            raise AssertionError("Refusing to confirm on the Quit screen:\n" + "\n".join(log))

        _click(api, button, log)
        return lines()

    try:
        # Home -> "App settings" -> first settings page.
        for _ in range(8):
            if any(line == "App settings" for line in lines()):
                break

            click("right")
        else:
            raise AssertionError("Never reached the settings entry.")

        click("both")

        # Walk the settings pages until "Blind signing" shows up, then toggle it.
        for _ in range(12):
            screen = lines()
            if any("blind signing" in line.lower() for line in screen):
                click("both")
                break

            click("right")
        else:
            raise AssertionError("Never reached the blind signing setting.")

        # Leave through "Back" (or the equivalent exit entry).
        for _ in range(12):
            screen = lines()
            if any(line in ("Back", "Exit") for line in screen):
                click("both")
                break

            click("right")

    finally:
        _emit("\n".join(["--- settings navigation ---", *log]))

    flags, _ = app.get_configuration()
    assert flags & 0x01, "Could not enable blind signing:\n" + "\n".join(log)


@pytest.fixture(scope="session")
def api() -> SpeculosApi:
    return SpeculosApi()


@pytest.fixture(scope="session")
def app(api) -> EthereumApp:
    transport = ledger_client.get_transport()
    return EthereumApp(transport)


@pytest.fixture(scope="session")
def blind_signing(api, app):
    _enable_blind_signing(api, app)


@pytest.fixture
def ledger_account(tmp_path):
    path = tmp_path / "speculos.json"
    path.write_text(json.dumps({"address": EXPECTED_ADDRESS, "hdpath": DEFAULT_PATH}))
    return LedgerAccount(account_file_path=path)


def _recover_tx(signed) -> str:
    return Account.recover_transaction(signed.serialize_transaction())


def test_app_configuration(app):
    flags, version = app.get_configuration()
    _emit(f"Ethereum app {version}, flags={flags:#04x}")
    if EXPECTED_APP_VERSION:
        assert version == EXPECTED_APP_VERSION


def test_test_seed_address_derivation():
    Account.enable_unaudited_hdwallet_features()
    derived = Account.from_mnemonic(SPECULOS_SEED, account_path="m/44'/60'/0'/0/0").address
    assert derived == EXPECTED_ADDRESS


@pytest.mark.parametrize("index", [0, 1, 7])
def test_get_address(ledger_account, index):
    Account.enable_unaudited_hdwallet_features()
    path = f"m/44'/60'/{index}'/0/0"
    expected = Account.from_mnemonic(SPECULOS_SEED, account_path=path).address
    assert ledger_account._client.app.get_address(path) == expected
    if index == 0:
        assert ledger_account._client.get_address() == EXPECTED_ADDRESS


@pytest.mark.parametrize("message", ["hello ape", "ape-ledger " * 30])
def test_sign_personal_message(ledger_account, api, message):
    with approving(api) as approver:
        signature = ledger_account.sign_message(message)

    assert approver.approved
    assert signature is not None
    recovered = Account.recover_message(
        encode_defunct(text=message), vrs=(signature.v, signature.r, signature.s)
    )
    assert recovered == EXPECTED_ADDRESS


def test_reject_personal_message(ledger_account, api):
    """Pressing through to the reject screen makes the plugin return None."""

    def reject():
        for _ in range(60):
            screen = api.screen()
            if any(re.match(r"^Reject( (transaction|message|operation))?$", ln) for ln in screen):
                api.press("both")
                return

            api.press("right")
            time.sleep(0.4)

    thread = threading.Thread(target=reject, daemon=True)
    thread.start()
    assert ledger_account.sign_message("please reject me") is None
    thread.join(timeout=10)


@pytest.mark.parametrize(
    "txn",
    [
        pytest.param(
            StaticFeeTransaction(
                chain_id=1,
                nonce=3,
                gas_limit=21000,
                gas_price=10**9,
                receiver=RECEIVER,
                value=10**15,
            ),
            id="legacy",
        ),
        pytest.param(
            DynamicFeeTransaction(
                chain_id=1,
                nonce=4,
                gas_limit=21000,
                max_fee=10**10,
                max_priority_fee=10**9,
                receiver=RECEIVER,
                value=1,
            ),
            id="type2",
        ),
        pytest.param(
            DynamicFeeTransaction(
                chain_id=1,
                nonce=5,
                gas_limit=30000,
                max_fee=10**10,
                max_priority_fee=10**9,
                receiver=RECEIVER,
                value=1,
                access_list=[{"address": "0x" + "22" * 20, "storageKeys": [SLOT_1, SLOT_2]}],
            ),
            id="type2-access-list",
        ),
    ],
)
def test_sign_transaction(ledger_account, api, txn):
    with approving(api) as approver:
        signed = ledger_account.sign_transaction(txn.model_copy(deep=True))

    assert approver.approved
    assert signed is not None
    assert _recover_tx(signed) == EXPECTED_ADDRESS


@pytest.mark.parametrize("chain_id", [11155111, 137])
def test_sign_legacy_transaction_large_chain_id(ledger_account, api, blind_signing, chain_id):
    """The device returns `v` truncated to one byte; make sure the full EIP-155 `v` is rebuilt."""
    txn = StaticFeeTransaction(
        chain_id=chain_id,
        nonce=9,
        gas_limit=21000,
        gas_price=10**9,
        receiver=RECEIVER,
        value=1,
    )
    with approving(api) as approver:
        signed = ledger_account.sign_transaction(txn)

    assert approver.approved
    assert signed is not None
    assert _recover_tx(signed) == EXPECTED_ADDRESS


@pytest.mark.parametrize("kind", ["legacy", "type2", "type2-access-list", "deploy"])
def test_sign_transaction_with_calldata(ledger_account, api, blind_signing, kind):
    calldata = (
        bytes.fromhex("a9059cbb") + bytes(12) + bytes.fromhex("33" * 20) + bytes(31) + b"\x01"
    )
    common = {"chain_id": 1, "nonce": 6, "gas_limit": 90000, "receiver": RECEIVER, "data": calldata}
    if kind == "legacy":
        txn = StaticFeeTransaction(gas_price=10**9, **common)
    elif kind == "type2":
        txn = DynamicFeeTransaction(max_fee=10**10, max_priority_fee=10**9, **common)
    elif kind == "type2-access-list":
        txn = DynamicFeeTransaction(
            max_fee=10**10,
            max_priority_fee=10**9,
            access_list=[{"address": "0x" + "22" * 20, "storageKeys": [SLOT_1]}],
            **common,
        )
    else:  # Contract deployment; long enough to span several 255-byte APDU chunks.
        common.pop("receiver")
        common["data"] = bytes.fromhex("6080604052348015") * 100
        txn = DynamicFeeTransaction(max_fee=10**10, max_priority_fee=10**9, **common)

    with approving(api) as approver:
        signed = ledger_account.sign_transaction(txn)

    assert approver.approved
    assert signed is not None
    assert _recover_tx(signed) == EXPECTED_ADDRESS


def test_access_list_transaction_is_rejected(ledger_account):
    from ape_ethereum.transactions import AccessListTransaction

    txn = AccessListTransaction(chain_id=1, nonce=0, gas_limit=21000, gas_price=1)
    with pytest.raises(LedgerSigningError):
        ledger_account.sign_transaction(txn)


class Person(BaseModel):
    name: str
    wallet: str


class Mail(EIP712Message):
    eip712_domain = EIP712Domain(  # type: ignore[assignment]
        chainId=1,
        name="Ether Mail",
        verifyingContract="0xCcCCccccCCCCcCCCCCCcCcCccCcCCCcCcccccccC",
        version="1",
    )
    sender: str
    contents: str


def test_sign_typed_data_v0(ledger_account, api, blind_signing):
    """EIP-712 "v0": only the domain and message hashes are sent, so blind signing is needed."""
    mail = Mail(sender="Alice", contents="Hello, Bob!")  # type: ignore[call-arg]
    with approving(api) as approver:
        signature = ledger_account.sign_message(mail)

    assert approver.approved
    assert signature is not None
    recovered = Account.recover_message(
        mail.signable_message, vrs=(signature.v, signature.r, signature.s)
    )
    assert recovered == EXPECTED_ADDRESS
