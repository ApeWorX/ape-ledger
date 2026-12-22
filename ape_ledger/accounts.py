import json
import os
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path
from typing import Any

import rich
from ape.api import AccountAPI, AccountContainerAPI, TransactionAPI
from ape.types import AddressType, MessageSignature, TransactionSignature
from ape_ethereum.transactions import (
    AccessListTransaction,
    DynamicFeeTransaction,
    SetCodeTransaction,
    SharedBlobTransaction,
    StaticFeeTransaction,
    TransactionType,
)
from eip712 import EIP712Message
from eth_account.messages import SignableMessage, encode_defunct
from eth_pydantic_types import HexBytes
from eth_utils import is_0x_prefixed, to_bytes

from ape_ledger._eth_app import LedgerCancel
from ape_ledger.client import SPECULOS_ENV_VAR, LedgerDeviceClient, get_device
from ape_ledger.exceptions import LedgerSigningError
from ape_ledger.hdpath import HDAccountPath, HDBasePath

EMULATOR_ACCOUNT_COUNT = 10

# Only legacy and EIP-1559 transactions are encoded for the device.
SUPPORTED_TX_TYPES = (TransactionType.STATIC.value, TransactionType.DYNAMIC.value)
_TX_TYPE_NAMES = {
    TransactionType.ACCESS_LIST.value: "EIP-2930 access-list",
    TransactionType.SHARED_BLOB.value: "EIP-4844 blob",
    TransactionType.SET_CODE.value: "EIP-7702 set-code",
}


def _transaction_type(txn: TransactionAPI) -> int:
    # NOTE: `type` defaults to the parent class value (0 or 2) unless the transaction was
    #   built through the ecosystem, so fall back to the concrete subclass.
    tx_type = int(txn.type)
    if tx_type in (TransactionType.STATIC.value, TransactionType.DYNAMIC.value):
        if isinstance(txn, AccessListTransaction):
            return TransactionType.ACCESS_LIST.value
        if isinstance(txn, SetCodeTransaction):
            return TransactionType.SET_CODE.value
        if isinstance(txn, SharedBlobTransaction):
            return TransactionType.SHARED_BLOB.value

    return tx_type


def _to_bytes(val) -> bytes:
    if val is None:
        return b""
    if isinstance(val, str) and is_0x_prefixed(val):
        return to_bytes(hexstr=val)
    if isinstance(val, str):
        return to_bytes(text=val)
    if isinstance(val, HexBytes):
        return bytes(val)
    return to_bytes(val)


class AccountContainer(AccountContainerAPI):
    name: str = "ledger"

    @property
    def accounts(self) -> Iterator[AccountAPI]:
        for account_file in self._account_files:
            yield LedgerAccount(container=self, account_file_path=account_file)

        if os.environ.get(SPECULOS_ENV_VAR):
            for account_id in range(EMULATOR_ACCOUNT_COUNT):
                yield EmulatorAccount(container=self, account_id=account_id)

    def __setitem__(self, address: AddressType, account: AccountAPI):
        raise NotImplementedError()

    def __delitem__(self, address: AddressType):
        raise NotImplementedError()

    @property
    def _account_files(self) -> Iterator[Path]:
        return self.data_folder.glob("*.json")

    @property
    def aliases(self) -> Iterator[str]:
        for account in self.accounts:
            yield account.alias

    def __len__(self) -> int:
        return len([*self.accounts])

    def save_account(self, alias: str, address: str, hd_path: str):
        """
        Save a new Ledger account to your ape configuration.
        """
        account_data = {"address": address, "hdpath": hd_path}
        path = self.data_folder.joinpath(f"{alias}.json")
        path.write_text(json.dumps(account_data))

    def delete_account(self, alias: str):
        path = self.data_folder.joinpath(f"{alias}.json")
        path.unlink(missing_ok=True)


def _echo_object_to_sign(obj: Any):
    if isinstance(obj, EIP712Message):
        # NOTE: pydantic models actually have very nice `rich.print` support
        rich.print(obj)

        # NOTE: Ledger Nano devices only show domain hash and message hash for EIP712
        _, domain_hash, message_hash = obj.signable_message
        rich.print(f"Domain Hash: 0x{domain_hash.hex().upper()}")
        rich.print(f"Message Hash: 0x{message_hash.hex().upper()}")

    else:  # NOTE: Do this to capture our native handling of TransactionAPI
        rich.print(str(obj))

    rich.print("\nPlease follow the prompts on your device.\n")


class LedgerAccount(AccountAPI):
    account_file_path: Path

    @property
    def alias(self) -> str:
        return self.account_file_path.stem

    @property
    def _client(self) -> LedgerDeviceClient:
        return get_device(self.hdpath)

    @property
    def address(self) -> AddressType:
        ecosystem = self.network_manager.get_ecosystem("ethereum")
        return ecosystem.decode_address(self.account_file["address"])

    @property
    def hdpath(self) -> HDAccountPath:
        raw_path = self.account_file["hdpath"]
        return HDAccountPath(raw_path)

    @property
    def account_file(self) -> dict:
        return json.loads(self.account_file_path.read_text())

    def sign_message(self, msg: Any, **signer_options) -> MessageSignature | None:
        use_eip712_package = isinstance(msg, EIP712Message)
        use_eip712 = use_eip712_package
        if isinstance(msg, str):
            msg_to_sign = encode_defunct(text=msg)
        elif isinstance(msg, int):
            msg_to_sign = encode_defunct(hexstr=HexBytes(msg).hex())
        elif isinstance(msg, bytes):
            msg_to_sign = encode_defunct(primitive=msg)
        elif use_eip712_package:
            # Using eip712 package.
            msg_to_sign = msg.signable_message
        elif isinstance(msg, SignableMessage):
            if msg.version == b"\x01":
                # Using EIP-712 without eip712 package.
                use_eip712 = True
            elif msg.version != b"E":
                try:
                    version_str = msg.version.decode("utf8")
                except Exception:
                    try:
                        version_str = HexBytes(msg.version).hex()
                    except Exception:
                        version_str = "<UnknownVersion>"

                raise LedgerSigningError(
                    f"Unsupported message-signing specification, (version={version_str})."
                )

            msg_to_sign = msg
        else:
            type_name = getattr(type(msg), "__name__", None)
            if not type_name:
                try:
                    type_name = str(type(msg))
                except Exception:
                    type_name = "<UnknownType>"

            raise LedgerSigningError(f"Cannot sign messages of type '{type_name}'.")

        # Echo original message.
        _echo_object_to_sign(msg)

        if use_eip712:
            header = HexBytes(msg_to_sign.header)
            body = HexBytes(msg_to_sign.body)
            try:
                signed_msg = self._client.sign_typed_data(header, body)

            except LedgerCancel:
                # NOTE: Only a rejection on the device means "no signature"; other device
                #   errors (locked, blind signing disabled, ...) must reach the caller.
                return None

        else:
            try:
                signed_msg = self._client.sign_message(msg_to_sign.body)

            except LedgerCancel:
                # NOTE: Only a rejection on the device means "no signature"; other device
                #   errors (locked, blind signing disabled, ...) must reach the caller.
                return None

        v, r, s = signed_msg
        return MessageSignature(v=v, r=HexBytes(r), s=HexBytes(s))

    def sign_transaction(self, txn: TransactionAPI, **kwargs) -> TransactionAPI | None:
        txn_dict: dict = {
            "nonce": txn.nonce,
            "gas": txn.gas_limit,
            "amount": txn.value,
            # NOTE: Pass raw bytes — `txn.data.hex()` is unprefixed on hexbytes>=1.3,
            # which would cause `_to_bytes` to UTF-8-encode the hex string.
            "data": bytes(txn.data),
            "destination": _to_bytes(txn.receiver),
            "chain_id": txn.chain_id,
        }
        # NOTE: Check the numeric type: type 1 subclasses StaticFeeTransaction and types 3
        #   and 4 subclass DynamicFeeTransaction, so isinstance() would sign them as type 0/2.
        tx_type = _transaction_type(txn)
        if tx_type not in SUPPORTED_TX_TYPES:
            name = _TX_TYPE_NAMES.get(tx_type, "Unknown")
            raise LedgerSigningError(
                f"{name} (type {tx_type}) transactions are not supported by the Ledger "
                "plugin. Use a legacy (type 0) or dynamic-fee (type 2) transaction instead."
            )

        if isinstance(txn, StaticFeeTransaction):
            txn_dict["gas_price"] = txn.gas_price

        elif isinstance(txn, DynamicFeeTransaction):
            txn_dict["max_fee_per_gas"] = txn.max_fee
            txn_dict["max_priority_fee_per_gas"] = txn.max_priority_fee
            if txn.access_list:
                txn_dict["access_list"] = [[ls.address, ls.storage_keys] for ls in txn.access_list]

        else:
            raise TypeError(type(txn))

        _echo_object_to_sign(txn)
        v, r, s = self._client.sign_transaction(txn_dict)
        txn.signature = TransactionSignature(
            v=v,
            r=HexBytes(r),
            s=HexBytes(s),
        )
        return txn


class EmulatorAccount(LedgerAccount):
    account_file_path: Path | None = None  # type: ignore[assignment]
    account_id: int

    @property
    def alias(self) -> str:
        return f"emulator-{self.account_id}"

    @property
    def hdpath(self) -> HDAccountPath:
        return HDBasePath().get_account_path(self.account_id)

    @cached_property
    def address(self) -> AddressType:
        ecosystem = self.network_manager.get_ecosystem("ethereum")
        return ecosystem.decode_address(self._client.get_address())
