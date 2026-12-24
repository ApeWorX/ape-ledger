import hashlib
import json
import os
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
ETHEREUM_APP_ELF = Path("build") / "nanos2" / "bin" / "app.elf"
LATEST_RELEASE_URL = "https://api.github.com/repos/LedgerHQ/app-ethereum/releases/latest"
GITHUB_TOKEN_ENV_VAR = "GITHUB_ACCESS_TOKEN"  # Same variable as ape.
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


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url)
    # Only the GitHub API gets the token; release downloads redirect to another host.
    if url.startswith("https://api.github.com/") and (
        token := os.environ.get(GITHUB_TOKEN_ENV_VAR)
    ):
        request.add_header("Authorization", f"Bearer {token}")

    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def get_latest_ethereum_app_release() -> tuple[str, str, str]:
    """
    Return the tag, Nano S Plus asset URL and sha256 digest of the latest
    LedgerHQ/app-ethereum release.
    """
    try:
        release = json.loads(_fetch(LATEST_RELEASE_URL))
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise LedgerAccountException(
            f"Could not look up the latest Ethereum app release at {LATEST_RELEASE_URL}: {err}"
        ) from err

    tag = release.get("tag_name") if isinstance(release, dict) else None
    if not tag:
        raise LedgerAccountException("The latest Ethereum app release has no tag.")

    asset = next(
        (
            a
            for a in release.get("assets") or []
            if a.get("name", "").startswith(f"app-{tag}-") and a["name"].endswith("-nanos2.elf")
        ),
        None,
    )
    if asset is None:
        raise LedgerAccountException(
            f"Ethereum app release {tag} has no Nano S Plus app (app-{tag}-nanos2.elf)."
        )

    digest = asset.get("digest") or ""
    if not digest.startswith("sha256:"):
        raise LedgerAccountException(
            f"Ethereum app release {tag} publishes no SHA-256 checksum for {asset['name']}."
        )

    return tag, asset["browser_download_url"], digest.removeprefix("sha256:")


def download_ethereum_app(folder: Path) -> Path:
    """
    Return Ledger's latest prebuilt Ethereum app for the Nano S Plus, downloading it to
    `folder` when it is not cached. The cached or downloaded file must match the
    checksum published with the release.
    """
    tag, url, sha256 = get_latest_ethereum_app_release()
    elf = folder / f"app-{tag}-nanos2.elf"
    if elf.is_file() and _sha256(elf) == sha256:
        return elf

    folder.mkdir(parents=True, exist_ok=True)
    try:
        data = _fetch(url)
    except (urllib.error.URLError, OSError) as err:
        raise LedgerAccountException(
            f"Could not download the Ethereum app from {url}: {err}"
        ) from err

    if (digest := hashlib.sha256(data).hexdigest()) != sha256:
        raise LedgerAccountException(
            f"Checksum mismatch for {elf.name}: expected {sha256}, got {digest}."
        )

    elf.write_bytes(data)
    return elf


def build_ethereum_app(folder: Path) -> Path:
    """Build the Nano S Plus Ethereum app from the latest release tag."""
    tag, _, _ = get_latest_ethereum_app_release()
    source = folder / f"app-ethereum-{tag}"
    elf = source / ETHEREUM_APP_ELF
    if elf.is_file():
        return elf

    source.mkdir(parents=True, exist_ok=True)
    run_command("git", "init", "-q", cwd=source)
    run_command(
        "git", "fetch", "-q", "--depth", "1", ETHEREUM_APP_REPO, f"refs/tags/{tag}", cwd=source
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
        "docker", "run", "-d", "--pull", "always", "--name", CONTAINER_NAME,
        "-v", f"{elf.resolve().parent}:/speculos/apps",
        "-p", f"{apdu_port}:9999", "-p", f"{api_port}:5000",
        SPECULOS_IMAGE, "--model", "nanosp", f"/speculos/apps/{elf.name}",
        "--display", "headless", "--apdu-port", "9999", "--api-port", "5000", *seed_args,
    )  # fmt: skip
    wait_for_emulator(api_port)


def stop_emulator():
    if run_command("docker", "ps", "-aq", "--filter", f"name=^{CONTAINER_NAME}$"):
        run_command("docker", "rm", "-f", CONTAINER_NAME)
