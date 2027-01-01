"""Owner-only exchange keys. Hand each fresh key to just one counterparty."""

import base64
import re
import secrets
from pathlib import Path
from typing import Annotated

import typer
from nacl.exceptions import CryptoError
from nacl.secret import SecretBox

from .domain import WalletError
from .files import read_private_text, write_new

InvoiceKey = Annotated[
    Path | None,
    typer.Option(
        "--invoice-key-file", help="Encrypt or read a one-time invoice with its own exchange key."
    ),
]
PREFIX = "xian-exchange-v1:"


def exchange_key(ctx: typer.Context, out: Annotated[Path, typer.Option()]):
    """Generate an independent shared key for one invoice or one sponsor request."""
    write_new(out, PREFIX + secrets.token_hex(SecretBox.KEY_SIZE) + "\n")
    ctx.obj.emit(
        {
            "key_file": str(out),
            "warning": "Send the key separately over a trusted private channel. Never reuse it.",
        }
    )


def box(path):
    key = read_private_text(path, label="exchange key", max_bytes=84).strip()
    if not re.fullmatch(PREFIX + "[0-9a-f]{64}", key):
        raise WalletError("invalid_exchange_key", "Use a fresh key from private exchange-key.")
    return SecretBox(bytes.fromhex(key.removeprefix(PREFIX)))


def seal(cipher, data):
    return base64.b64encode(cipher.encrypt(data)).decode()


def canonical_bytes(text):
    data = base64.b64decode(text, validate=True)
    if base64.b64encode(data).decode() != text:
        raise ValueError("Noncanonical base64")
    return data


def unseal(cipher, text):
    try:
        return cipher.decrypt(canonical_bytes(text))
    except (ValueError, CryptoError) as exc:
        raise WalletError("invalid_exchange", "Cannot authenticate the encrypted file.") from exc
