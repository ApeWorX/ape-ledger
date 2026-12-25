# Quick Start

Ape Ledger is a plugin for Ape Framework which integrates with Ledger devices
to load and create accounts, sign messages, and sign transactions.

## Dependencies

- [python3](https://www.python.org/downloads) version 3.10 or greater.

## Installation

### via `pip`

You can install the latest release via [`pip`](https://pypi.org/project/pip/):

```bash
pip install ape-ledger
```

### via `setuptools`

You can clone the repository and use [`setuptools`](https://github.com/pypa/setuptools) for the most up-to-date version:

```bash
git clone https://github.com/ApeWorX/ape-ledger.git
cd ape-ledger
python3 setup.py install
```

## Quick Usage

You must:

- have the Ledger USB device connected
- have the Ledger USB device unlocked (by entering the passcode)
- and have the Ethereum app open.

Then, add accounts:

```bash
ape ledger add <alias>
```

Ledger accounts have the following capabilities in `ape`:

1. Can sign transactions
2. Can sign messages using the default EIP-191 specification
3. Can sign messages using the EIP-712 specification

### Adjust HD Path

If you need to adjust your HD path, use the `--hd-path` flag when adding the account.

```bash
ape ledger add <alias> --hd-path "m/44'/60'/0'/0/{x}"
```

`{x}` indicates the account node. Note that excluding `{x}` assumes the account node is at the end
of the path.

The default HD path for the Ledger plugin is `m/44'/60'/{x}'/0/0`.
See https://github.com/MyCryptoHQ/MyCrypto/issues/2070 for more information.

## List accounts

To list just your Ledger accounts in `ape`, do:

```bash
ape ledger list
```

## Remove accounts

You can also remove accounts:

```bash
ape ledger delete <alias>
```

## Testing with the Ledger emulator

You can use [Speculos](https://github.com/LedgerHQ/speculos), Ledger's device emulator, in place of a physical device.
All you need is [Docker](https://www.docker.com/).

Start the emulator:

```bash
ape ledger start-emulator
```

The first run downloads Ledger's latest released Ethereum app for the Nano S Plus, checks it against the checksum published with the release, and caches it.
It prints the line to point the plugin at the emulator:

```bash
export APE_LEDGER_SPECULOS=127.0.0.1:9999
```

With `APE_LEDGER_SPECULOS` set, the plugin lists ten emulator accounts, `emulator-0` through `emulator-9`, so there is nothing to add:

```bash
ape ledger list
```

Open http://127.0.0.1:5001 to see the device screen and press its buttons.
Signing EIP-712 messages or transactions with calldata requires blind signing, which you enable under "App settings" on the device screen.

Use `--seed` to start the emulator with your own mnemonic, `--elf` to load an app you built yourself, `--build` to build the app from source instead of downloading it, and `--port` / `--api-port` to change the ports.
Stop it with:

```bash
ape ledger stop-emulator
```

To run the emulator test suite, which approves every prompt and enables blind signing for you:

```bash
pytest tests/emulator -n 0
```

These tests skip when `APE_LEDGER_SPECULOS` is unset.
Set `APE_LEDGER_SPECULOS_API` if the emulator web UI is not at `http://127.0.0.1:5001`.

## Development

Please see the [contributing guide](CONTRIBUTING.md) to learn more how to contribute to this project.
Comments, questions, criticisms and pull requests are welcomed.
