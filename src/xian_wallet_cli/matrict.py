"""Local MatRiCT+ engine transport and durable encrypted backup files."""

import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .domain import WalletError
from .files import read_private_text, write_new_bytes

MAX_BACKUP_BYTES = 64 * 1024 * 1024
ONE_PRIVATE_PIECE = (
    "Your private XIAN is in one piece, and a payment needs two. Add an empty second one first: "
    "xian-wallet private prepare-spending WALLET --from ACCOUNT --out PLAN"
)
POOL_TOO_SMALL = (
    "The private pool is still too small to hide a payment. It needs at least 100 notes."
)
HISTORY_CHANGED = (
    "The node changed the finalized private history. Do not pay before you know why, "
    "and compare with another node."
)
# The engine's own words are a contract. Anything else it says may contain what a person typed.
ENGINE_ERRORS = {
    "four separate spendable notes must cover both the payment and private fee": (
        "private_fee_notes",
        "Use four private notes that cover the payment and fee in two pairs.",
    ),
    "wallet password, backup or scope is incorrect": (
        "invalid_backup",
        "That password is not right, or the wallet file belongs to another network.",
    ),
    "invalid encrypted wallet": ("invalid_backup", "This is not a private wallet file."),
    "invalid one-time native XIAN invoice": (
        "invalid_invoice",
        "This is not a one-time private invoice.",
    ),
    "invoice belongs to another pool": (
        "invalid_invoice",
        "This invoice belongs to another network.",
    ),
    "one-time invoice has already been used": (
        "used_invoice",
        "This invoice has already been used. Ask for a new one.",
    ),
    "private balance does not cover this amount": (
        "not_enough_private_xian",
        "Not enough private XIAN for this amount.",
    ),
    "a second private note is required": ("one_private_piece", ONE_PRIVATE_PIECE),
    "no two private notes cover this amount": (
        "split_private_balance",
        "Your balance covers this amount, but one payment cannot. Send a smaller amount.",
    ),
    "at least 100 distinct funded ledger notes are required": ("pool_too_small", POOL_TOO_SMALL),
    "49 distinct co-created funded candidate pairs are required": (
        "pool_too_small",
        POOL_TOO_SMALL,
    ),
    "unable to sample 49 distinct mixed-origin candidate pairs": (
        "pool_too_small",
        POOL_TOO_SMALL,
    ),
    "finalized wallet history rolled back": ("invalid_pool_history", HISTORY_CHANGED),
    "finalized note history changed": ("invalid_pool_history", HISTORY_CHANGED),
    "finalized serial history changed": ("invalid_pool_history", HISTORY_CHANGED),
    "finalized state changed at the same block": ("invalid_pool_history", HISTORY_CHANGED),
    "local MatRiCT prover is required": (
        "engine_unavailable",
        "The local wallet engine is incomplete. Install it again with "
        "scripts/install-matrict-engine.sh.",
    ),
}


def execute(op: str, scope: dict, password: str | None = None, **fields) -> dict:
    """Only the installed local engine receives the password and encrypted wallet."""
    request = {"version": 1, "op": op, "scope": scope, **fields}
    if password is not None:
        request["password"] = password
    try:
        proc = subprocess.run(
            ["xian-matrict-wallet"],
            input=json.dumps(request, separators=(",", ":")).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
    except FileNotFoundError as exc:
        raise WalletError(
            "engine_unavailable",
            "Private XIAN requires the local wallet engine. See scripts/install-matrict-engine.sh "
            "and add the installed bin directory to PATH.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise WalletError("engine_timeout", "The local MatRiCT+ engine timed out.") from exc
    return engine_reply(proc)


def engine_reply(proc) -> dict:
    try:
        reply = json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise WalletError(
            "engine_failed", "The local MatRiCT+ engine returned no valid reply."
        ) from exc
    if not isinstance(reply, dict) or reply.get("ok") is not True or proc.returncode != 0:
        # Pass only known literal messages. An arbitrary engine error may contain user input.
        error = reply.get("error") if isinstance(reply, dict) else None
        if isinstance(error, str) and error in ENGINE_ERRORS:
            raise WalletError(*ENGINE_ERRORS[error])
        raise WalletError("engine_failed", "The local MatRiCT+ engine rejected the request.")
    return reply


def read_backup(path: Path) -> dict:
    data = read_private_text(path, label="encrypted MatRiCT+ backup", max_bytes=MAX_BACKUP_BYTES)
    try:
        backup = json.loads(data)
    except ValueError as exc:
        raise WalletError("invalid_backup", "Invalid encrypted MatRiCT+ backup.") from exc
    if not isinstance(backup, dict):
        raise WalletError("invalid_backup", "Expected an encrypted MatRiCT+ backup object.")
    return backup


@contextmanager
def locked_backup(path: Path):
    """A stable sibling lock covers read/prove/persist across rename and crashes."""
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise WalletError("unsafe_backup_lock", "Use an owner-only MatRiCT+ wallet directory.")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield read_backup(path)
    finally:
        os.close(fd)


def save_backup(path: Path, backup: dict, *, replace: bool) -> None:
    if not isinstance(backup, dict) or not backup:
        raise WalletError("invalid_backup", "The local engine did not return an encrypted backup.")
    data = (json.dumps(backup, separators=(",", ":")) + "\n").encode()
    if len(data) > MAX_BACKUP_BYTES:
        raise WalletError("backup_too_large", "The encrypted MatRiCT+ backup exceeds 64 MiB.")
    if replace:
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(temporary.name, path)
    else:
        write_new_bytes(path, data)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inspect_record(scope: dict, operation: str, record: str) -> dict:
    result = execute("inspect", scope, record=record)
    digest = hashlib.sha3_384(base64.b64decode(record, validate=True)).hexdigest()
    if result.get("operation") != operation or result.get("record_hash") != digest:
        raise WalletError("invalid_record", "The public record differs from the reviewed call.")
    details = {"record_hash": digest}
    if operation in {"deposit", "withdraw"}:
        amount = result.get("amount")
        if not isinstance(amount, str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", amount):
            raise WalletError("invalid_record", "The public amount is missing or invalid.")
        details["amount_atoms"] = amount
    if operation == "withdraw":
        recipient = result.get("recipient")
        if not isinstance(recipient, str) or not re.fullmatch(r"[0-9a-f]{64}", recipient):
            raise WalletError("invalid_record", "The public withdrawal recipient is invalid.")
        details["withdraw_to"] = recipient
    return details
