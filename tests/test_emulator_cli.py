import hashlib
import io
import json
import urllib.error

import pytest
from ape import config
from ape._cli import cli

from ape_ledger import emulator
from ape_ledger.exceptions import LedgerAccountException

APP = b"released app"
TAG = "1.24.0"
ASSET = f"app-{TAG}-nanos2.elf"
ASSET_URL = f"https://github.com/LedgerHQ/app-ethereum/releases/download/{TAG}/{ASSET}"


def release(assets=None):
    if assets is None:
        assets = [
            {
                "name": f"app-{TAG}-nanox.elf",
                "browser_download_url": "nanox",
                "digest": "sha256:00",
            },
            {
                "name": ASSET,
                "browser_download_url": ASSET_URL,
                "digest": f"sha256:{hashlib.sha256(APP).hexdigest()}",
            },
        ]
    return {"tag_name": TAG, "assets": assets}


@pytest.fixture
def github(mocker):
    responses = {"api": release(), "asset": APP}
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        key = "api" if request.full_url == emulator.LATEST_RELEASE_URL else "asset"
        result = responses[key]
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(json.dumps(result).encode() if key == "api" else result)

    mocker.patch("urllib.request.urlopen", side_effect=urlopen)
    responses["calls"] = calls
    return responses


def asset_calls(github):
    return [c for c in github["calls"] if c.full_url != emulator.LATEST_RELEASE_URL]


def test_download_ethereum_app(github, tmp_path):
    elf = emulator.download_ethereum_app(tmp_path / "speculos")
    assert elf == tmp_path / "speculos" / ASSET
    assert elf.read_bytes() == APP
    assert [c.full_url for c in asset_calls(github)] == [ASSET_URL]


def test_download_ethereum_app_uses_cache(github, tmp_path):
    (tmp_path / ASSET).write_bytes(APP)
    assert emulator.download_ethereum_app(tmp_path).read_bytes() == APP
    assert not asset_calls(github)


def test_download_ethereum_app_replaces_corrupt_cache(github, tmp_path):
    (tmp_path / ASSET).write_bytes(b"corrupt")
    assert emulator.download_ethereum_app(tmp_path).read_bytes() == APP
    assert len(asset_calls(github)) == 1


def test_download_ethereum_app_checksum_mismatch(github, tmp_path):
    github["asset"] = b"tampered"
    with pytest.raises(LedgerAccountException, match="Checksum mismatch"):
        emulator.download_ethereum_app(tmp_path)

    assert not (tmp_path / ASSET).exists()


def test_download_ethereum_app_download_error(github, tmp_path):
    github["asset"] = urllib.error.URLError("offline")
    with pytest.raises(LedgerAccountException, match="Could not download"):
        emulator.download_ethereum_app(tmp_path)


def test_latest_release_lookup_error(github):
    github["api"] = urllib.error.HTTPError(emulator.LATEST_RELEASE_URL, 403, "rate limit", {}, None)
    with pytest.raises(LedgerAccountException, match="Could not look up"):
        emulator.get_latest_ethereum_app_release()


def test_latest_release_missing_asset(github):
    github["api"] = release(assets=[])
    with pytest.raises(LedgerAccountException, match="no Nano S Plus app"):
        emulator.get_latest_ethereum_app_release()


@pytest.mark.parametrize("digest", [None, "md5:00"])
def test_latest_release_missing_digest(github, digest):
    github["api"] = release(
        assets=[{"name": ASSET, "browser_download_url": ASSET_URL, "digest": digest}]
    )
    with pytest.raises(LedgerAccountException, match="no SHA-256 checksum"):
        emulator.get_latest_ethereum_app_release()


def test_latest_release_sends_token_only_to_api(github, monkeypatch):
    monkeypatch.setenv(emulator.GITHUB_TOKEN_ENV_VAR, "secret")
    emulator.get_latest_ethereum_app_release()
    github["asset"] = APP
    emulator._fetch(ASSET_URL)
    api_call, asset_call = github["calls"]
    assert api_call.get_header("Authorization") == "Bearer secret"
    assert not asset_call.has_header("Authorization")


def test_latest_release_without_token(github, monkeypatch):
    monkeypatch.delenv(emulator.GITHUB_TOKEN_ENV_VAR, raising=False)
    emulator.get_latest_ethereum_app_release()
    assert not github["calls"][0].has_header("Authorization")


@pytest.fixture
def emulator_calls(mocker):
    return {
        "download": mocker.patch.object(emulator, "download_ethereum_app", return_value="app.elf"),
        "build": mocker.patch.object(emulator, "build_ethereum_app", return_value="app.elf"),
        "start": mocker.patch.object(emulator, "start_emulator"),
    }


def test_start_emulator_downloads_released_app(runner, emulator_calls):
    result = runner.invoke(cli, ("ledger", "start-emulator"))
    assert result.exit_code == 0, result.output
    emulator_calls["download"].assert_called_once_with(config.DATA_FOLDER / "ledger" / "speculos")
    emulator_calls["build"].assert_not_called()
    emulator_calls["start"].assert_called_once_with("app.elf", 9999, 5001, seed=None)


def test_start_emulator_build(runner, emulator_calls):
    result = runner.invoke(cli, ("ledger", "start-emulator", "--build"))
    assert result.exit_code == 0, result.output
    emulator_calls["build"].assert_called_once()
    emulator_calls["download"].assert_not_called()


def test_start_emulator_elf(runner, emulator_calls, tmp_path):
    elf = tmp_path / "app.elf"
    elf.write_bytes(APP)
    result = runner.invoke(cli, ("ledger", "start-emulator", "--elf", str(elf)))
    assert result.exit_code == 0, result.output
    emulator_calls["download"].assert_not_called()
    emulator_calls["build"].assert_not_called()
    assert emulator_calls["start"].call_args.args[0] == elf


def test_start_emulator_elf_and_build(runner, emulator_calls, tmp_path):
    elf = tmp_path / "app.elf"
    elf.write_bytes(APP)
    result = runner.invoke(cli, ("ledger", "start-emulator", "--elf", str(elf), "--build"))
    assert result.exit_code != 0
    assert "not both" in result.output
    emulator_calls["start"].assert_not_called()
