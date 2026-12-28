"""Versioned Argon2id and XChaCha20-Poly1305 account backups."""

import json
from typing import Annotated, ClassVar, Literal

from nacl import pwhash, secret, utils
from nacl.exceptions import CryptoError
from pydantic import Field, StringConstraints, ValidationError, model_validator
from xian_py.transaction import canonical_json
from xian_py.wallet import HDWallet, Wallet

from .domain import Address, Document, WalletError, hybrid_sdk
from .files import read_private_text

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")]
AccountIndex = Annotated[int, Field(ge=0, le=2**32 - 1)]
# Accounts of strict networks have numbers up to here, in all wallets.
MAX_INDEX = 2**31 - 1
Salt = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


def optional():
    """A field that older entries don't have. It must not change what they were sealed with."""
    return Field(default=None, exclude_if=lambda value: value is None)


class Account(Document):
    """``address`` belongs to the Ed25519 key, or to the only keys of the kinds watch and keys.

    ``new_address`` is the account of the same phrase on strict networks."""

    name: Name
    address: Address
    kind: Literal["mnemonic", "private_key", "watch", "keys"]
    index: AccountIndex | None = None
    new_address: Address | None = optional()


class SealedKeys(Document):
    """The keys of one address on one network, where they aren't those of the phrase."""

    chain_id: str
    address: Address
    salt: Salt
    ciphertext: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{80,40000}$")]

    @property
    def aad(self) -> bytes:
        return keys_aad(self.chain_id, self.address)

    def backup(self, password: str) -> dict:
        return json.loads(unseal(password, self.salt, self.ciphertext, self.aad))

    def open(self, password: str):
        return hybrid_sdk().HybridWallet(self.backup(password))


class AccountBackup(Document):
    MAX_BYTES: ClassVar[int] = 262_144

    version: Literal["xian-wallet-vault-v1"] = "xian-wallet-vault-v1"
    account: Account
    salt: Salt | None = None
    ciphertext: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{80,2048}$")] | None = None
    keys: Annotated[list[SealedKeys], Field(min_length=1, max_length=8)] | None = optional()

    @model_validator(mode="after")
    def valid_custody(self):
        parts = [value is not None for value in (self.salt, self.ciphertext, self.keys)]
        valid = {"watch": [False, False, False], "keys": [False, False, True]}
        if parts != valid.get(self.account.kind, [True, True, parts[2]]):
            raise ValueError("invalid account custody record")
        return self

    @property
    def aad(self) -> bytes:
        return canonical_json(
            {"version": self.version, "account": self.account.model_dump()}
        ).encode()

    @property
    def addresses(self) -> set[str]:
        found = {self.account.address, self.account.new_address}
        return {address for address in found if address is not None}

    @property
    def secret_addresses(self) -> set[str]:
        """The addresses that follow from the phrase or key itself, without separate keys."""
        return self.addresses if self.account.kind in ("mnemonic", "private_key") else set()

    def key_records(self, password: str) -> list[dict]:
        """Which separate keys these are, as the networks write it down."""
        return [item.backup(password)["record"] for item in self.keys or ()]

    def signs_for(self, address: str) -> bool:
        return self.account.kind != "watch" and address in self.addresses

    def keys_for(self, chain_id: str, address: str) -> SealedKeys | None:
        for item in self.keys or ():
            if (item.chain_id, item.address) == (chain_id, address):
                return item
        return None

    def with_keys(self, new: SealedKeys) -> AccountBackup:
        others = [
            item
            for item in self.keys or ()
            if (item.chain_id, item.address) != (new.chain_id, new.address)
        ]
        return AccountBackup.model_validate(
            {**self.model_dump(), "keys": [item.model_dump() for item in (*others, new)]}
        )

    def signer(self, password: str, chain_id: str, address: str):
        """What signs for one of the addresses of this account on this network."""
        if not self.signs_for(address):
            raise WalletError("wrong_signer", "The signing account does not match the sender.")
        if keys := self.keys_for(chain_id, address):
            return keys.open(password)
        if self.account.kind == "keys":
            raise WalletError("wrong_signer", "This account has no keys for this network.")
        if address == self.account.new_address:
            return new_account(self.secret_text(password), self.account.index).on_chain(chain_id)
        return self.unlock(password)

    def check_password(self, password: str) -> None:
        for item in self.keys or ():
            item.open(password)
        if self.account.kind != "keys":
            self.unlock(password)

    def secret_text(self, password: str) -> str:
        if self.account.kind in ("watch", "keys"):
            raise WalletError("watch_only", "A watch-only account has no signing key.")
        text = unseal(password, self.salt, self.ciphertext, self.aad)
        if (
            account_wallet(self.account.kind, text, self.account.index).public_key
            != self.account.address
        ):
            raise WalletError("invalid_backup", "The backup does not restore its recorded address.")
        return text

    def unlock(self, password: str) -> Wallet:
        return account_wallet(self.account.kind, self.secret_text(password), self.account.index)


def account_box(password: str, salt: bytes) -> secret.Aead:
    return secret.Aead(
        pwhash.argon2id.kdf(
            secret.Aead.KEY_SIZE,
            password.encode(),
            salt,
            opslimit=pwhash.argon2id.OPSLIMIT_MODERATE,
            memlimit=pwhash.argon2id.MEMLIMIT_MODERATE,
        )
    )


def seal(password: str, text: str, aad: bytes) -> dict:
    if len(password) < 12:
        raise WalletError("weak_password", "Use a vault password of at least 12 characters.")
    salt = utils.random(pwhash.argon2id.SALTBYTES)
    ciphertext = bytes(account_box(password, salt).encrypt(text.encode(), aad))
    return {"salt": salt.hex(), "ciphertext": ciphertext.hex()}


def unseal(password: str, salt: str, ciphertext: str, aad: bytes) -> str:
    try:
        box = account_box(password, bytes.fromhex(salt))
        return box.decrypt(bytes.fromhex(ciphertext), aad).decode()
    except (CryptoError, ValueError) as exc:
        raise WalletError("vault_locked", "The password or encrypted backup is invalid.") from exc


def keys_aad(chain_id: str, address: str) -> bytes:
    return canonical_json(
        {"version": "xian-wallet-keys-v1", "chain_id": chain_id, "address": address}
    ).encode()


def seal_keys(backup: dict, password: str) -> SealedKeys:
    """The active keys of an account, from its opened backup."""
    chain_id, address = backup["chain_id"], backup["sender"]
    sealed = seal(password, canonical_json(backup), keys_aad(chain_id, address))
    return SealedKeys(chain_id=chain_id, address=address, **sealed)


def new_account(phrase: str, index: int):
    hybrid_sdk()
    from xian_py.account import AccountWallet

    return AccountWallet.from_mnemonic(phrase, index)


def account_wallet(kind: str, text: str, index: int | None = None) -> Wallet:
    try:
        if kind == "mnemonic" and index is not None:
            return Wallet.from_mnemonic(text, account_index=index)
        if kind == "private_key":
            return Wallet(text)
    except (ValueError, ValidationError) as exc:
        raise WalletError("invalid_account_secret", "The account secret is invalid.") from exc
    raise WalletError("invalid_account_secret", "This account cannot be used for signing.")


def seal_account(
    name: str,
    kind: Literal["mnemonic", "private_key"],
    text: str,
    password: str,
    *,
    index: int | None = None,
    keys: list[SealedKeys] | None = None,
) -> AccountBackup:
    has_new = kind == "mnemonic" and index is not None and index <= MAX_INDEX
    account = Account(
        name=name,
        address=account_wallet(kind, text, index).public_key,
        kind=kind,
        index=index,
        new_address=new_account(text, index).public_key if has_new else None,
    )
    aad = canonical_json(
        {"version": "xian-wallet-vault-v1", "account": account.model_dump()}
    ).encode()
    return AccountBackup(account=account, keys=keys, **seal(password, text, aad))


def new_mnemonic() -> str:
    return HDWallet().mnemonic_str


def secret_file(path, label: str) -> str:
    return read_private_text(path, label=label, max_bytes=2048).rstrip("\r\n")
