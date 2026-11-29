"""Read historical BN254 note archives on their original network."""

import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

import typer
from nacl import pwhash, utils
from nacl.exceptions import CryptoError
from pydantic import StringConstraints

from .accounts_cli import PasswordFile, password_for
from .domain import Contract, Document, Network, WalletError
from .files import write_new
from .vault import account_box, secret_file

archive = typer.Typer(
    no_args_is_help=True, help="Recover and scan historical note backups on their original chain."
)


class ShieldedScope(Document):
    version: Literal["xian-wallet-shielded-v1"] = "xian-wallet-shielded-v1"
    contract: Contract
    network: Network


class Snapshot(Document):
    scope: ShieldedScope
    salt: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    ciphertext: str


def toolkit():
    try:
        import xian_zk
    except ImportError as exc:
        raise WalletError(
            "shielded_unavailable", "Install the wallet's legacy-archive extra to read old backups."
        ) from exc
    return xian_zk


def is_mlkem_archive(wallet) -> bool:
    from xian_zk.pq_note_delivery import PQNoteKeys

    return isinstance(wallet.key_bundle, PQNoteKeys)


def validate_archive_scope(plaintext: str, scope: ShieldedScope) -> None:
    backup = json.loads(plaintext)
    if not isinstance(backup, dict) or "suite" in backup:
        raise WalletError("snapshot_format", "Unrecognized shielded wallet archive.")
    if "delivery_version" in backup or "ml_kem_768_seed" in backup:
        if (
            type(backup.get("delivery_version")) is not int
            or backup["delivery_version"] != 3
            or "viewing_private_key" in backup
        ):
            raise WalletError("snapshot_format", "Invalid ML-KEM wallet archive.")
        if backup.get("chain_id") != scope.network.chain_id:
            raise WalletError(
                "network_mismatch", "The shielded archive belongs to a different network."
            )


def read_snapshot(path: Path, password: str):
    with path.open("rb") as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise WalletError("snapshot_too_large", "The shielded snapshot exceeds 8 MiB.")
    snapshot = Snapshot.model_validate_json(data)
    try:
        box = account_box(password, bytes.fromhex(snapshot.salt))
        plaintext = box.decrypt(
            bytes.fromhex(snapshot.ciphertext), snapshot.scope.model_dump_json().encode()
        )
        decoded = plaintext.decode()
        validate_archive_scope(decoded, snapshot.scope)
        wallet = toolkit().ShieldedWallet.from_json(decoded)
    except (CryptoError, ValueError, KeyError) as exc:
        raise WalletError("vault_locked", "The password or shielded snapshot is invalid.") from exc
    if wallet.asset_id != toolkit().asset_id_for_contract(snapshot.scope.contract):
        raise WalletError("asset_mismatch", "The shielded snapshot belongs to a different asset.")
    return snapshot.scope, wallet


def write_snapshot(path: Path, scope: ShieldedScope, wallet, password: str) -> None:
    if len(password) < 12:
        raise WalletError("weak_password", "Use a vault password of at least 12 characters.")
    plaintext = wallet.to_json()
    validate_archive_scope(plaintext, scope)
    salt = utils.random(pwhash.argon2id.SALTBYTES)
    ciphertext = account_box(password, salt).encrypt(
        plaintext.encode(), scope.model_dump_json().encode()
    )
    snapshot = Snapshot(scope=scope, salt=salt.hex(), ciphertext=bytes(ciphertext).hex())
    data = snapshot.model_dump_json()
    if len(data) > 8 * 1024 * 1024:
        raise WalletError("snapshot_too_large", "The shielded snapshot exceeds 8 MiB.")
    write_new(path, data + "\n")


@archive.command("import-seed")
def import_seed(
    ctx: typer.Context,
    contract: str,
    out: Annotated[Path, typer.Option()],
    seed_file: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Import an existing private seed into an encrypted historical snapshot."""
    zk = toolkit()
    scope = ShieldedScope(contract=contract, network=asyncio.run(ctx.obj.node().identity()))
    asset = zk.asset_id_for_contract(contract)
    seed = secret_file(seed_file, "historical shielded seed")
    validate_archive_scope(seed, scope)
    wallet = zk.ShieldedWallet.from_seed_json(seed)
    if wallet.asset_id != asset:
        raise WalletError("asset_mismatch", "The shielded seed belongs to a different asset.")
    write_snapshot(out, scope, wallet, password_for(ctx, password_file, confirm=True))
    ctx.obj.emit({"contract": scope.contract, "historical_snapshot": str(out)})


@archive.command("export-recovery")
def export_recovery(
    ctx: typer.Context,
    snapshot: Path,
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Write a private shielded recovery seed to an owner-only file."""
    scope, wallet = read_snapshot(snapshot, password_for(ctx, password_file))
    write_new(out, wallet.export_seed_json() + "\n")
    ctx.obj.emit({"contract": scope.contract, "recovery_file": str(out)})


async def check_scope(node, scope: ShieldedScope) -> None:
    if await node.identity() != scope.network:
        raise WalletError("network_mismatch", "The shielded wallet is for a different network.")


async def index_records(node, scope: ShieldedScope, wallet) -> None:
    """Use contract-scoped BDS events and get payloads only from matching transaction outputs."""
    await check_scope(node, scope)
    async with node.client as client:
        status = await client.get_bds_status()
        if status.indexed_height is None:
            raise WalletError("indexer_unavailable", "Shielded sync needs a BDS index.")
        await sync_pages(client, scope.contract, wallet)
        spent = []
        for note in wallet.spendable_notes():
            if await client.call(
                scope.contract, "is_nullifier_spent", {"nullifier": note.nullifier}
            ):
                spent.append(note.nullifier)
        wallet.apply_spent_nullifiers(spent)


async def sync_pages(client, contract: str, wallet) -> None:
    page_size = 100
    full_scan = is_mlkem_archive(wallet)
    while True:
        events = await client.list_events(
            contract,
            "ShieldedOutputsCommitted",
            limit=page_size,
            after_id=wallet.last_output_event_id or 0,
        )
        if not events:
            return
        for event in events:
            if event.id is None or event.id <= (wallet.last_output_event_id or 0):
                raise WalletError(
                    "invalid_shielded_index", "The shielded event cursor did not advance."
                )
            data = event.data or {}
            commitments = data["commitments_blob"].split("|")
            start = int(data["note_index_start"])
            receipt = await client.get_tx(event.tx_hash)
            call = (receipt.transaction or {}).get("payload", {}).get("kwargs", {})
            payloads = {
                commitment: (slot, payload)
                for slot, (commitment, payload) in enumerate(
                    zip(call.get("output_commitments", []), call.get("output_payloads") or [])
                )
            }
            if full_scan and any(c and c not in payloads for c in commitments):
                raise WalletError(
                    "incomplete_history", "Missing a version 3 output in the receipt."
                )
            wallet.sync_records(
                [
                    {
                        "index": start + index,
                        "commitment": commitment,
                        "output_index": payloads[commitment][0] if commitment in payloads else None,
                        "payload": payloads[commitment][1] if commitment in payloads else None,
                    }
                    for index, commitment in enumerate(commitments)
                    if commitment
                ]
            )
            wallet.last_output_event_id = event.id
        if len(events) < page_size:
            return


@archive.command()
def sync(
    ctx: typer.Context,
    snapshot: Path,
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Update note history and save a fresh encrypted snapshot."""
    password = password_for(ctx, password_file)
    scope, wallet = read_snapshot(snapshot, password)
    asyncio.run(index_records(ctx.obj.node(), scope, wallet))
    write_snapshot(out, scope, wallet, password)
    ctx.obj.emit(
        {
            "contract": scope.contract,
            "amount": str(sum(note.amount for note in wallet.spendable_notes())),
            "scanned_outputs": wallet.last_scanned_index,
            "snapshot": str(out),
        }
    )
