"""Key rotation and recovery. Key material stays on the offline signer."""

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field
from xian_py.exception import AccountError
from xian_py.transaction import canonical_json, prepare_transaction

from .domain import AccountAuthority, Address, Document, UInt, WalletError, hybrid_sdk
from .files import read_private_text, write_new
from .vault import AccountBackup, new_account


def credential(path: Path, password: str, role: str, authority: AccountAuthority, *, master=False):
    from cryptography.exceptions import InvalidTag
    from xian_py.account_master import read_account_credential

    text = read_private_text(path, label="hybrid credential", max_bytes=100_000)
    try:
        kinds = {"xian-account-master-encrypted"}
        if not master:
            kinds.add("xian-account-backup-encrypted")
        if json.loads(text).get("kind") not in kinds:
            raise ValueError
        backup = read_account_credential(text, password, role)
        if (
            backup["chain_id"] != authority.network.chain_id
            or backup["sender"] != authority.sender
            or backup["record"] != authority.record
            or (backup.get("policy_version") == 2 and authority.policy["version"] != 2)
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, InvalidTag) as exc:
        raise WalletError(
            "authority_mismatch",
            "The credential could not authenticate this role and current account record.",
        ) from exc
    return backup


def phrase_recovery(entry: AccountBackup, password: str, authority: AccountAuthority) -> dict:
    """The recovery keys of an account that still has the keys of its phrase."""
    from xian_py.account_master import account_backup_from_master

    if entry.account.new_address != authority.sender or entry.account.kind != "mnemonic":
        raise WalletError("wrong_signer", "The account does not match the authority.")
    keys = new_account(entry.secret_text(password), entry.account.index)
    if keys.public_record != authority.record:
        raise WalletError("keys_replaced", str(AccountError("keys_replaced")))
    return account_backup_from_master(keys.master(authority.network.chain_id), "recovery")


def publish_draft(draft, password, folder, *, operation, nonce, chi, authority=None):
    sdk = hybrid_sdk()
    if len(password) < 12:
        raise WalletError("weak_password", "Use a backup password of at least 12 characters.")
    folder.mkdir(mode=0o700)
    master = folder / "master.json"
    write_new(master, draft.export_master_backup(password))
    draft.verify_master_backup(master.read_text(), password)
    active = folder / "active.json"
    write_new(active, draft.export_backup("active", password))
    if sdk.decrypt_backup(active.read_text(), password) != draft.active:
        raise WalletError("backup_mismatch", "The active backup did not reopen to the same keys.")
    sender = draft.active["sender"]
    payload = {
        "chain_id": draft.active["chain_id"],
        "sender": sender,
        "contract": "_accounts",
        "function": operation,
        "nonce": nonce,
        "chi_supplied": chi,
        "kwargs": {"record": draft.active["record"]},
    }
    signed = draft.sign(payload, authority)
    write_new(folder / "transition.json", canonical_json(signed))
    return {
        "address": sender,
        "tx_hash": prepare_transaction(signed).tx_hash,
        "directory": str(folder),
    }


class TransitionPayload(Document):
    contract: Literal["_accounts"]
    function: Literal["rotate", "recover"]
    sender: Address
    nonce: UInt
    chain_id: str
    chi_supplied: Annotated[int, Field(ge=1, le=2**53 - 1)]
    kwargs: dict


def read_transition(path: Path, address: str):
    sdk = hybrid_sdk()
    with path.open("rb") as stream:
        raw = stream.read(65_537)
    if len(raw) > 65_536:
        raise WalletError("invalid_transition", "The signed account transition exceeds 64 KiB.")
    try:
        document = sdk.exact_dict(json.loads(raw), {"metadata", "payload"})
        payload = TransitionPayload.model_validate(document["payload"])
        metadata = sdk.exact_dict(document["metadata"], {"tx_format", "auth"})
        fields = {"scheme", "signature", "active_proof", "recovery_proof"}
        auth = sdk.exact_dict(metadata["auth"], fields)
        record = sdk.AccountRecord.from_dict(sdk.exact_dict(payload.kwargs, {"record"})["record"])
        if metadata["tx_format"] != sdk.TX_FORMAT or payload.sender != address:
            raise ValueError("invalid transition format or sender")
        if auth["scheme"] != sdk.SCHEME or record.epoch == 0:
            raise ValueError("invalid key change")
        message = canonical_json(document["payload"]).encode()
        check_proof(
            record.active,
            record.epoch,
            message,
            auth["active_proof"],
            "new_active",
        )
        check_proof(record.recovery, record.epoch, message, auth["recovery_proof"], "new_recovery")
        return document
    except (TypeError, ValueError, KeyError) as exc:
        raise WalletError(
            "invalid_transition", "Expected a signed account transition for the specified address."
        ) from exc


def check_proof(keys, epoch, message, proof, role):
    from xian_accounts.hybrid import AUTH_BYTES, hex_bytes, verify

    if not verify(keys, epoch, message, hex_bytes(proof, AUTH_BYTES), role=role):
        raise ValueError("invalid account transition signature")


async def relay_transition(node, path: Path, address: str, wait: float):
    from .chain import current_authority, submit_prepared

    document = read_transition(path, address)
    payload = document["payload"]
    network = await node.identity()
    if network.chain_id != payload["chain_id"]:
        raise WalletError("network_mismatch", "The signed transition belongs to another chain.")
    transaction = prepare_transaction(document)
    # A successful rotation itself changes the record needed to verify the old proof.
    receipt = await node.lookup(transaction.tx_hash)
    if receipt is not None:
        return receipt
    authority = await current_authority(node, network, address)
    if authority is None or authority.record is None:
        raise WalletError("missing_authority", "The network does not have keys of this account.")
    current = hybrid_sdk().AccountRecord.from_dict(authority.record)
    if current.epoch + 1 != payload["kwargs"]["record"]["epoch"]:
        raise WalletError("stale_authority", "The key change does not follow the current epoch.")
    try:
        check_proof(
            current.recovery,
            current.epoch,
            canonical_json(payload).encode(),
            document["metadata"]["auth"]["signature"],
            "authority",
        )
    except ValueError as exc:
        raise WalletError(
            "invalid_transition", "The current recovery authority did not sign this key change."
        ) from exc
    return await submit_prepared(node, transaction, wait)
