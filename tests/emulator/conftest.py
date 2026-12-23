import os
import re
import sys
import threading
import time

import pytest
import requests
from ape import accounts

from ape_ledger import client as ledger_client
from ape_ledger._eth_app import EthereumApp

# Speculos' built-in default seed, which `start-emulator` uses unless `--seed` is given.
SPECULOS_SEED = (
    "glory promote mansion idle axis finger extra february uncover one trip resource lawn "
    "turtle enact monster seven myth punch hobby comfort wild raise skin"
)
EXPECTED_APP_VERSION = "1.24.0"

IDLE_SCREENS = ("app is ready", "app settings", "app info", "quit app", "signed")
APPROVAL_SCREENS = ("sign", "accept", "approve", "blind signing ahead")
REJECT_LINE = re.compile(r"^reject( (transaction|message|operation))?$")
SCREEN_POLL_SECONDS = 0.3


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    setattr(item, f"rep_{call.when}", outcome.get_result())


@pytest.fixture(scope="session")
def speculos_api_url():
    return os.environ.get("APE_LEDGER_SPECULOS_API", "http://127.0.0.1:5001")


@pytest.fixture(scope="session")
def read_screen(speculos_api_url):
    def fn() -> str:
        response = requests.get(
            f"{speculos_api_url}/events", params={"currentscreenonly": "true"}, timeout=5
        )
        response.raise_for_status()
        return " | ".join(event["text"] for event in response.json()["events"]).lower()

    return fn


@pytest.fixture(scope="session")
def press_button(speculos_api_url, read_screen):
    def fn(button: str):
        # Never confirm on the "Quit app" screen, which would close the Ethereum app.
        if button == "both" and "quit app" in read_screen():
            raise AssertionError("Refusing to confirm on the Quit app screen.")

        response = requests.post(
            f"{speculos_api_url}/button/{button}",
            json={"action": "press-and-release"},
            timeout=5,
        )
        response.raise_for_status()
        time.sleep(SCREEN_POLL_SECONDS)

    return fn


@pytest.fixture(scope="session")
def press_until(read_screen, press_button):
    def fn(button: str, *targets: str, max_presses: int = 10) -> str:
        for _ in range(max_presses):
            screen = read_screen()
            if any(target in screen for target in targets):
                return screen

            press_button(button)

        raise AssertionError(f"Never reached a screen showing {targets}.")

    return fn


@pytest.fixture(scope="session")
def navigate_home(press_button, press_until):
    def fn():
        if "back" in press_until("right", "back", "quit app"):
            press_button("both")

        press_until("left", "app is ready")

    return fn


@pytest.fixture(scope="session")
def eth_app():
    return EthereumApp(ledger_client.get_transport())


@pytest.fixture(scope="session", autouse=True)
def enable_blind_signing(press_button, press_until, navigate_home, eth_app):
    navigate_home()
    press_until("right", "app settings")
    press_button("both")
    if "disabled" in press_until("left", "blind signing"):
        press_button("both")

    navigate_home()
    flags, _ = eth_app.get_configuration()
    assert flags & 0x01, "Could not enable blind signing."


class DeviceDriver(threading.Thread):
    """Presses through review screens to approve (or reject) the pending request."""

    def __init__(self, read_screen, press_button, speculos_api_url: str, reject: bool = False):
        super().__init__(daemon=True)
        self.speculos_api_url = speculos_api_url
        self.read_screen = read_screen
        self.press_button = press_button
        self.reject = reject
        self.stop_event = threading.Event()
        self.log: list[str] = []
        # Screens shown since the last clear, as (text, x, y). Speculos lists a new screen's
        # texts before it removes the previous screen's, so screens are told apart by position.
        self.seen: list[tuple[str, int, int]] = []

    def clear_screens(self):
        """Forget earlier screens, e.g. the approval that funded the account."""
        requests.delete(f"{self.speculos_api_url}/events", timeout=5).raise_for_status()
        self.seen = []

    def record_screens(self):
        """Remember every screen shown so far; polling can miss screens shown only briefly."""
        response = requests.get(f"{self.speculos_api_url}/events", timeout=5)
        response.raise_for_status()
        events = [(e["text"].strip().lower(), e["x"], e["y"]) for e in response.json()["events"]]
        # Events are only appended or cleared, so anything past what was seen is new.
        if events[: len(self.seen)] == self.seen:
            self.seen.extend(events[len(self.seen) :])
        else:
            self.seen = events

    def screens(self) -> list[str]:
        """The recorded screens, each as its texts joined in display order."""
        screens: list[list[tuple[int, int, str]]] = [[]]
        positions: set[tuple[int, int]] = set()
        for text, x, y in self.seen:
            if (x, y) in positions:
                screens.append([])
                positions = set()

            screens[-1].append((y, x, text))
            positions.add((x, y))

        return [" ".join(t for _, _, t in sorted(screen)) for screen in screens]

    def wait_for_result(self) -> list[str]:
        deadline = time.monotonic() + 5
        while True:
            self.record_screens()
            screens = self.screens()
            if any(s.endswith(("signed", "rejected")) for s in screens):
                return screens
            if time.monotonic() > deadline:
                return screens

            time.sleep(SCREEN_POLL_SECONDS)

    @property
    def approved(self) -> bool:
        """Whether the device approved, i.e. showed a "... signed" screen without rejecting."""
        screens = self.wait_for_result()
        rejected = any(REJECT_LINE.match(s) for s in screens)
        return not rejected and any(s.endswith("signed") for s in screens)

    @property
    def rejected(self) -> bool:
        return any(s.endswith("rejected") for s in self.wait_for_result())

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.record_screens()
                screen = self.read_screen()
                if self.reject and any(REJECT_LINE.match(p.strip()) for p in screen.split("|")):
                    self.log.append(f"BOTH  <- {screen}")
                    self.press_button("both")
                elif screen.startswith(APPROVAL_SCREENS):
                    if self.reject:
                        self.press_button("right")
                    else:
                        self.log.append(f"BOTH  <- {screen}")
                        self.press_button("both")
                elif screen.startswith("reject"):
                    if self.reject:
                        self.log.append(f"BOTH  <- {screen}")
                        self.press_button("both")
                    else:
                        self.press_button("left")
                elif not any(idle_screen in screen for idle_screen in IDLE_SCREENS):
                    self.log.append(f"RIGHT <- {screen}")
                    self.press_button("right")
                else:
                    time.sleep(SCREEN_POLL_SECONDS)

            except (requests.RequestException, AssertionError) as err:
                self.log.append(f"error: {err}")
                time.sleep(SCREEN_POLL_SECONDS)


@pytest.fixture
def approve_on_device(read_screen, press_button, speculos_api_url):
    approver = DeviceDriver(read_screen, press_button, speculos_api_url)
    requests.delete(f"{speculos_api_url}/events", timeout=5).raise_for_status()
    approver.start()
    yield approver
    approver.stop_event.set()
    approver.join()


@pytest.fixture
def reject_on_device(read_screen, press_button, speculos_api_url):
    rejecter = DeviceDriver(read_screen, press_button, speculos_api_url, reject=True)
    requests.delete(f"{speculos_api_url}/events", timeout=5).raise_for_status()
    rejecter.start()
    yield rejecter
    rejecter.stop_event.set()
    rejecter.join()


@pytest.fixture(autouse=True)
def dump_screen_on_failure(request, speculos_api_url):
    yield
    report = getattr(request.node, "rep_call", None)
    if report is None or not report.failed or not os.environ.get("APE_LEDGER_SPECULOS"):
        return

    try:
        current = requests.get(
            f"{speculos_api_url}/events", params={"currentscreenonly": "true"}, timeout=5
        ).json()["events"]
        history = requests.get(f"{speculos_api_url}/events", timeout=5).json()["events"][-40:]
    except (requests.RequestException, ValueError, KeyError) as err:
        current, history = [{"text": f"<screen unavailable: {err}>"}], []

    lines = [
        "--- screen now: " + " | ".join(e["text"] for e in current),
        "--- screen history ---",
        *(str(event.get("text")) for event in history),
    ]
    sys.stderr.write("\n".join(lines) + "\n")


@pytest.fixture
def ledger_account(approve_on_device):
    account = accounts.load("emulator-0")
    accounts.test_accounts[0].transfer(account, "1 ether")
    approve_on_device.clear_screens()
    return account
