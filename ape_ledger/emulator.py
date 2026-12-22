import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from ape_ledger.exceptions import LedgerAccountException

CONTAINER_NAME = "ape-ledger-emulator"
SPECULOS_IMAGE = "ghcr.io/ledgerhq/speculos:latest"
APP_BUILDER_IMAGE = "ghcr.io/ledgerhq/ledger-app-builder/ledger-app-builder-lite:latest"
ETHEREUM_APP_REPO = "https://github.com/LedgerHQ/app-ethereum.git"
ETHEREUM_APP_COMMIT = "692cf0f760171281234b75ae353ad1aa9e03cded"
ETHEREUM_APP_ELF = Path("build") / "nanos2" / "bin" / "app.elf"
EMULATOR_READY_TIMEOUT_SECONDS = 60


def run_command(*args: str, cwd: Path | None = None) -> str:
    if not shutil.which(args[0]):
        raise LedgerAccountException(f"`{args[0]}` is required to run the Ledger emulator.")

    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise LedgerAccountException(f"`{' '.join(args)}` failed:\n{result.stderr.strip()}")

    return result.stdout.strip()


def build_ethereum_app(folder: Path) -> Path:
    source = folder / f"app-ethereum-{ETHEREUM_APP_COMMIT[:7]}"
    elf = source / ETHEREUM_APP_ELF
    if elf.is_file():
        return elf

    source.mkdir(parents=True, exist_ok=True)
    run_command("git", "init", "-q", cwd=source)
    run_command(
        "git", "fetch", "-q", "--depth", "1", ETHEREUM_APP_REPO, ETHEREUM_APP_COMMIT, cwd=source
    )
    run_command("git", "checkout", "-q", "FETCH_HEAD", cwd=source)
    run_command("git", "submodule", "update", "-q", "--init", "--depth", "1", cwd=source)
    run_command(
        "docker", "run", "--rm", "-v", f"{source}:/app", "-w", "/app",
        APP_BUILDER_IMAGE, "make", "TARGET=nanos2",
    )  # fmt: skip
    return elf


def wait_for_emulator(api_port: int):
    deadline = time.monotonic() + EMULATOR_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{api_port}/events", timeout=2)
            return

        except (urllib.error.URLError, ConnectionError):
            time.sleep(1)

    raise LedgerAccountException(
        f"The Ledger emulator did not start, see `docker logs {CONTAINER_NAME}`."
    )


def start_emulator(elf: Path, apdu_port: int, api_port: int, seed: str | None = None):
    stop_emulator()
    seed_args = ("--seed", seed) if seed else ()
    run_command(
        "docker", "run", "-d", "--name", CONTAINER_NAME,
        "-v", f"{elf.resolve().parent}:/speculos/apps",
        "-p", f"{apdu_port}:9999", "-p", f"{api_port}:5000",
        SPECULOS_IMAGE, "--model", "nanosp", f"/speculos/apps/{elf.name}",
        "--display", "headless", "--apdu-port", "9999", "--api-port", "5000", *seed_args,
    )  # fmt: skip
    wait_for_emulator(api_port)


def stop_emulator():
    if run_command("docker", "ps", "-aq", "--filter", f"name=^{CONTAINER_NAME}$"):
        run_command("docker", "rm", "-f", CONTAINER_NAME)
