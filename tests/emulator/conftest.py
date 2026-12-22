import os
import threading
import time

import pytest
import requests
from ape import accounts

IDLE_SCREENS = ("app is ready", "app settings", "app info", "quit app", "signed")
APPROVAL_SCREENS = ("sign", "accept", "approve", "blind signing ahead")
SCREEN_POLL_SECONDS = 0.3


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
def press_button(speculos_api_url):
    def fn(button: str):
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


@pytest.fixture(scope="session", autouse=True)
def enable_blind_signing(press_button, press_until, navigate_home):
    navigate_home()
    press_until("right", "app settings")
    press_button("both")
    if "disabled" in press_until("left", "blind signing"):
        press_button("both")

    navigate_home()


@pytest.fixture
def approve_on_device(read_screen, press_button):
    stop_event = threading.Event()

    def approve_prompts():
        while not stop_event.is_set():
            screen = read_screen()
            if screen.startswith(APPROVAL_SCREENS):
                press_button("both")
            elif screen.startswith("reject"):
                press_button("left")
            elif not any(idle_screen in screen for idle_screen in IDLE_SCREENS):
                press_button("right")
            else:
                time.sleep(SCREEN_POLL_SECONDS)

    approver = threading.Thread(target=approve_prompts, daemon=True)
    approver.start()
    yield
    stop_event.set()
    approver.join()


@pytest.fixture
def ledger_account(approve_on_device):
    account = accounts.load("emulator-0")
    accounts.test_accounts[0].transfer(account, "1 ether")
    return account
