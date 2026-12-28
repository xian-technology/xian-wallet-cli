"""The encrypted backup file of a whole wallet, as the browser and mobile wallets write it."""

import base64
import hashlib
import json
import secrets
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .domain import Address, Document, WalletError, hybrid_sdk
from .vault import MAX_INDEX

# The private XIAN of the other wallets can make a file several megabytes long.
MAX_BYTES = 16 * 1024 * 1024
ITERATIONS = 600_000
DAMAGED = "This wallet file is damaged. Nothing was changed."


class Encryption(Document):
    algorithm: Literal["AES-256-GCM"]
    kdf: Literal["PBKDF2-SHA256"]
    iterations: Annotated[int, Field(ge=ITERATIONS, le=2_000_000)]
    salt: str
    iv: str


class SealedWallet(Document):
    # 3 says that the file has keys of accounts besides those of the phrase.
    version: Literal[2, 3]
    kind: Literal["xian-wallet-backup"]
    encryption: Encryption
    ciphertext: str


class Part(BaseModel):
    """A part of the file. What a newer wallet adds is kept apart, so that it can be named."""

    model_config = ConfigDict(extra="allow", strict=True, frozen=True)


class FileAccount(Part):
    index: Annotated[int, Field(ge=0)]
    name: str
    publicKey: Address | None = None
    privateKey: str | None = None
    newAccountNumber: Annotated[int, Field(ge=0, le=MAX_INDEX)] | None = None


class FileVault(Part):
    """Keys of accounts on networks with strict accounts, where they aren't those of the phrase."""

    version: Literal[1]
    active: Annotated[list[dict], Field(max_length=1000)]
    retained: Annotated[list[dict], Field(max_length=1000)] = []
    pending: Annotated[list[dict], Field(max_length=1000)] = []
    upgrades: Annotated[list[dict], Field(max_length=1000)] = []


class FileNetwork(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    id: str
    name: str
    rpcUrl: str
    chainId: str | None = None
    # Only this wallet writes it. The others don't pin the first block.
    firstBlockHash: str | None = None
    strictAccounts: bool | None = None
    dollarToken: str | None = None
    builtin: bool | None = None


class FileToken(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    contract: str
    name: str | None = None
    symbol: str | None = None


class WalletFile(Part):
    version: Literal[1]
    type: Literal["mnemonic", "privateKey"]
    mnemonic: str | None = None
    privateKey: str | None = None
    accounts: Annotated[list[FileAccount], Field(min_length=1, max_length=1000)]
    accountVault: FileVault | None = None
    knownChains: dict[str, dict] | None = None
    networkPresets: list[FileNetwork] = []
    activeNetworkId: str | None = None
    activeAccountIndex: int | None = None
    watchedAssets: list[FileToken] = []
    assetNetworkStates: dict[str, dict[str, dict]] | None = None
    privateProfiles: list[dict] | None = None

    @property
    def unknown(self) -> list[str]:
        """Names of the parts that this wallet doesn't know."""
        parts = [self, *self.accounts, *([self.accountVault] if self.accountVault else [])]
        return sorted({name for part in parts for name in part.model_extra})


def damaged(reason: Exception | None = None) -> WalletError:
    error = WalletError("invalid_backup", DAMAGED)
    error.__cause__ = reason
    return error


def is_wallet_file(text: str) -> bool:
    """Whether this is a file of a whole wallet, and not the one of a single account."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise WalletError("invalid_document", "This is not a backup of this wallet.") from exc
    return isinstance(value, dict) and value.get("kind") == "xian-wallet-backup"


def read_backup_text(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise WalletError("invalid_document", f"The file exceeds {MAX_BYTES // 1024**2} MiB.")
    try:
        return raw.decode()
    except ValueError as exc:
        raise WalletError("invalid_document", "This is not a backup of this wallet.") from exc


def _file_key(password: str, salt: bytes, iterations: int):
    hybrid_sdk()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, 32))


def open_wallet_file(text: str, password: str) -> WalletFile:
    hybrid_sdk()
    from cryptography.exceptions import InvalidTag

    try:
        sealed = SealedWallet.model_validate_json(text)
        secret = sealed.encryption
        salt, iv, ciphertext = (
            base64.b64decode(value, validate=True)
            for value in (secret.salt, secret.iv, sealed.ciphertext)
        )
        clear = _file_key(password, salt, secret.iterations).decrypt(iv, ciphertext, None)
        value = json.loads(clear)
        if "shieldedStateSnapshots" in value:
            raise ValueError("a file of an early test version")
        file = WalletFile.model_validate(value)
        if (sealed.version == 3) != (file.accountVault is not None):
            raise ValueError("the version does not fit the keys")
    except InvalidTag as exc:
        raise WalletError(
            "invalid_backup",
            "That password is not right, or the file was changed. Nothing was changed here.",
        ) from exc
    except (ValueError, TypeError, RecursionError, ValidationError) as exc:
        raise damaged(exc) from exc
    return file


def seal_wallet_file(value: dict, password: str) -> str:
    if len(password) < 12:
        raise WalletError("weak_password", "Use a file password of at least 12 characters.")
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    clear = json.dumps(value, ensure_ascii=False).encode()
    ciphertext = _file_key(password, salt, ITERATIONS).encrypt(iv, clear, None)

    def text(raw: bytes) -> str:
        return base64.b64encode(raw).decode()

    sealed = SealedWallet(
        version=3 if value.get("accountVault") else 2,
        kind="xian-wallet-backup",
        encryption=Encryption(
            algorithm="AES-256-GCM",
            kdf="PBKDF2-SHA256",
            iterations=ITERATIONS,
            salt=text(salt),
            iv=text(iv),
        ),
        ciphertext=text(ciphertext),
    )
    return sealed.model_dump_json(indent=2) + "\n"
