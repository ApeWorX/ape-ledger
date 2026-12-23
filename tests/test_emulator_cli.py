import hashlib
import io
import urllib.error

import pytest
from ape import config
from ape._cli import cli

from ape_ledger import emulator
from ape_ledger.exceptions import LedgerAccountException

APP = b"released app"


@pytest.fixture
def released_app(mocker):
    mocker.patch.object(emulator, "RELEASED_APP_SHA256", hashlib.sha256(APP).hexdigest())
    return mocker.patch("urllib.request.urlopen", return_value=io.BytesIO(APP))


def test_download_ethereum_app(released_app, tmp_path):
    elf = emulator.download_ethereum_app(tmp_path / "speculos")
    assert elf == tmp_path / "speculos" / emulator.RELEASED_APP_ELF
    assert elf.read_bytes() == APP
    released_app.assert_called_once()
    assert released_app.call_args.args[0] == emulator.RELEASED_APP_URL


def test_download_ethereum_app_uses_cache(released_app, tmp_path):
    (tmp_path / emulator.RELEASED_APP_ELF).write_bytes(APP)
    assert emulator.download_ethereum_app(tmp_path).read_bytes() == APP
    released_app.assert_not_called()


def test_download_ethereum_app_replaces_corrupt_cache(released_app, tmp_path):
    (tmp_path / emulator.RELEASED_APP_ELF).write_bytes(b"corrupt")
    assert emulator.download_ethereum_app(tmp_path).read_bytes() == APP
    released_app.assert_called_once()


def test_download_ethereum_app_checksum_mismatch(released_app, tmp_path):
    released_app.return_value = io.BytesIO(b"tampered")
    with pytest.raises(LedgerAccountException, match="Checksum mismatch"):
        emulator.download_ethereum_app(tmp_path)

    assert not (tmp_path / emulator.RELEASED_APP_ELF).exists()


def test_download_ethereum_app_network_error(released_app, tmp_path):
    released_app.side_effect = urllib.error.URLError("offline")
    with pytest.raises(LedgerAccountException, match="Could not download"):
        emulator.download_ethereum_app(tmp_path)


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
