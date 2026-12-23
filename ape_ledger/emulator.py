import hashlib
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from ape_ledger.exceptions import LedgerAccountException

CONTAINER_NAME = "ape-ledger-emulator"
# Pinned by digest (what "latest" pointed at on 2026-12-12); Speculos publishes no version tags.
SPECULOS_IMAGE = (
    "ghcr.io/ledgerhq/speculos"
    "@sha256:56c7ec84c903147dac28e68706d3241218a3d9beb9562dd4a8c02947b2a24f47"
)
APP_BUILDER_IMAGE = "ghcr.io/ledgerhq/ledger-app-builder/ledger-app-builder-lite:latest"
ETHEREUM_APP_REPO = "https://github.com/LedgerHQ/app-ethereum.git"
ETHEREUM_APP_VERSION = "1.24.0"
ETHEREUM_APP_COMMIT = "692cf0f760171281234b75ae353ad1aa9e03cded"
ETHEREUM_APP_ELF = Path("build") / "nanos2" / "bin" / "app.elf"
RELEASED_APP_ELF = f"app-{ETHEREUM_APP_VERSION}-nanos2.elf"
RELEASED_APP_URL = (
    f"https://github.com/LedgerHQ/app-ethereum/releases/download/"
    f"{ETHEREUM_APP_VERSION}/{RELEASED_APP_ELF}"
)
RELEASED_APP_SHA256 = "0e4005b32369e5cd3152ab6bd887a421b8daf0c6705da0b8c299fcc80d2c101b"
EMULATOR_READY_TIMEOUT_SECONDS = 60


def run_command(*args: str, cwd: Path | None = None) -> str:
    if not shutil.which(args[0]):
        raise LedgerAccountException(f"`{args[0]}` is required to run the Ledger emulator.")

    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise LedgerAccountException(f"`{' '.join(args)}` failed:\n{result.stderr.strip()}")

    return result.stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download_ethereum_app(folder: Path) -> Path:
    """
    Return Ledger's official prebuilt Ethereum app for the Nano S Plus, downloading it
    to `folder` on first use. A cached copy that fails the checksum is downloaded again.
    """
    elf = folder / RELEASED_APP_ELF
    if elf.is_file() and _sha256(elf) == RELEASED_APP_SHA256:
        return elf

    folder.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(RELEASED_APP_URL, timeout=60) as response:
            data = response.read()
    except (urllib.error.URLError, OSError) as err:
        raise LedgerAccountException(
            f"Could not download the Ethereum app from {RELEASED_APP_URL}: {err}"
        ) from err

    if (digest := hashlib.sha256(data).hexdigest()) != RELEASED_APP_SHA256:
        raise LedgerAccountException(
            f"Checksum mismatch for {RELEASED_APP_ELF}: expected {RELEASED_APP_SHA256}, "
            f"got {digest}."
        )

    elf.write_bytes(data)
    return elf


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
