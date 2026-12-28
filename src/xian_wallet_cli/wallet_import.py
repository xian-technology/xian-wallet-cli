"""Take a backup file of a whole wallet into this one, without touching what is here."""

import asyncio
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field

from pydantic import TypeAdapter, ValidationError
from xian_py.exception import XianException

from .addresses import free_name, note_strict
from .chain import current_authority, rpc_url
from .domain import Contract, Network, WalletError, hybrid_sdk
from .profiles import LOCAL_RPC, NetworkProfile, Token, token_key
from .state import Store, insert_record
from .vault import (
    Account,
    AccountBackup,
    SealedKeys,
    account_wallet,
    new_account,
    seal_account,
    seal_keys,
)
from .wallet_file import FileAccount, FileNetwork, FileToken, WalletFile, damaged

# How the other wallets call their own entry for a node on the same computer.
LOCAL_IDS = ("local-node", "xian-local")
KeysOf = tuple[str, str]  # The network and the address of some keys.


@dataclass(frozen=True)
class FileKeys:
    """The keys that a file has for one address on one network."""

    active: dict | None = None
    # Keys of changes that were not finished when the file was written.
    unfinished: tuple[dict, ...] = ()
    earlier: tuple[dict, ...] = ()

    @property
    def every(self) -> list[dict]:
        return [*([self.active] if self.active else []), *self.unfinished, *self.earlier]

    def current(self, record: dict | None) -> dict | None:
        """The ones that the network has."""
        return next((keys for keys in self.every if _is_current(keys, record)), None)


@dataclass
class Plan:
    """What a file changes here. Nothing is written before all of it is known."""

    new: list[AccountBackup] = field(default_factory=list)
    here: list[str] = field(default_factory=list)
    renewed: list[tuple[AccountBackup, AccountBackup]] = field(default_factory=list)
    networks: list[NetworkProfile] = field(default_factory=list)
    tokens: list[Token] = field(default_factory=list)
    strict: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _is_current(keys: dict, record: dict | None) -> bool:
    if record is not None:
        return keys["record"] == record
    # The network learns the first keys of an account of a phrase with its first transaction.
    from xian_accounts.hybrid import AccountRecord, account_address

    own = AccountRecord.from_dict(keys["record"])
    return own.epoch == 0 and account_address(own) == keys["sender"]


def _fitting_name(text: str, fallback: str) -> str:
    """A name from another wallet in the letters that names have here."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", plain).strip("-_.") or fallback


# --- the accounts ------------------------------------------------------------------------


def vault_keys(file: WalletFile) -> dict[KeysOf, FileKeys]:
    """All keys in the file that aren't those of a phrase, checked one by one."""
    sdk = hybrid_sdk()
    from xian_py.account_master import account_backup_from_master

    vault = file.accountVault
    if vault is None:
        return {}

    def checked(values) -> dict[KeysOf, list[dict]]:
        found = defaultdict(list)
        for value in values:
            keys = sdk.validate_backup(value)
            if keys["role"] != "active":
                raise ValueError("recovery keys can't sign payments")
            found[keys["chain_id"], keys["sender"]].append(keys)
        return found

    active = checked(vault.active)
    unfinished = checked(
        [
            *(item["candidate"] for item in vault.pending),
            *(account_backup_from_master(item["master"], "active") for item in vault.upgrades),
        ]
    )
    earlier = checked(vault.retained)
    return {
        place: FileKeys(next(iter(active[place]), None), (*unfinished[place],), (*earlier[place],))
        for place in dict.fromkeys([*active, *unfinished, *earlier])
    }


def _seed(text: str) -> str:
    """32 bytes of a key, which some wallets write with 0x and its address behind it."""
    seed = text.strip().lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{64}([0-9a-f]{64})?", seed):
        raise ValueError("not a private key")
    return seed[:64]


@dataclass(frozen=True)
class Secret:
    """An account of the file: what it is made of here."""

    name: str
    kind: str
    text: str
    index: int | None = None

    @property
    def old_address(self) -> str:
        return account_wallet(self.kind, self.text, self.index).public_key

    @property
    def addresses(self) -> set[str]:
        if self.kind != "mnemonic":
            return {self.old_address}
        return {self.old_address, new_account(self.text, self.index).public_key}


def _entry_seed(entry: FileAccount, file: WalletFile, words: str | None) -> str:
    """The key of an entry. Files of earlier versions leave out what follows from the rest."""
    text = entry.privateKey or file.privateKey
    if words and not entry.privateKey:
        text = account_wallet("mnemonic", words, entry.index).private_key
    if text is None:
        raise ValueError("an account without a key")
    return _seed(text)


def _entry_number(entry: FileAccount, words: str | None, address: str) -> int | None:
    """Which account of the phrase an entry is, if it is one."""
    if words is None or entry.newAccountNumber is not None:
        return entry.newAccountNumber if words else None
    # Files of earlier versions don't say it.
    same = account_wallet("mnemonic", words, entry.index).public_key == address
    return entry.index if same else None


def _account_secrets(entry: FileAccount, file: WalletFile, words, seeds) -> list[Secret]:
    """One entry of the file. ``seeds``: the keys of accounts that were given other ones."""
    seed = _entry_seed(entry, file, words)
    own = account_wallet("private_key", seed).public_key
    address = entry.publicKey or own
    if own != address and (address, seed) not in seeds:
        raise ValueError("a key of another address")
    name, number = _fitting_name(entry.name, "Account"), _entry_number(entry, words, address)
    found = [] if number is None else [Secret(name, "mnemonic", words, number)]
    if own == address and address not in {secret.old_address for secret in found}:
        found.append(Secret(name, "private_key", seed))
    return found


def account_secrets(file: WalletFile, keys: dict[KeysOf, FileKeys]) -> list[Secret]:
    words = " ".join(file.mnemonic.split()) if file.mnemonic else None
    seeds = {
        (address, item["secret"]["ed25519_seed"])
        for (_chain, address), group in keys.items()
        for item in group.every
    }
    found = [
        secret for entry in file.accounts for secret in _account_secrets(entry, file, words, seeds)
    ]
    if words and not any(secret.kind == "mnemonic" for secret in found):
        found.append(Secret("Recovery-phrase", "mnemonic", words, 0))
    return found


# --- the keys of changed accounts ---------------------------------------------------------


async def committed_records(node, places) -> dict[KeysOf, dict | None]:
    """What the network in use says about these addresses, as far as it can be asked."""
    try:
        network = await node.identity()
        found = {}
        for chain_id, address in places:
            if chain_id == network.chain_id:
                authority = await current_authority(node, network, address)
                if authority is not None:
                    found[chain_id, address] = authority.record
        return found
    except WalletError, XianException, OSError:
        return {}


def _unfinished(group: FileKeys, name: str, chain_id: str, current: dict | None) -> list[str]:
    if not group.unfinished or current in group.unfinished:
        return []
    return [
        f"A change of the keys of {name} on {chain_id} was not finished when this file was "
        "written. Keep the file: only it has the new keys. Finish the change in the wallet that "
        "began it, then open its new backup here."
    ]


def _chosen_keys(group: FileKeys, name: str, chain_id: str, current: dict | None, asked: bool):
    """The keys for an account that is new here, and what to say about them."""
    notes = _unfinished(group, name, chain_id, current)
    if current is not None:
        return current, notes
    if group.active is None and not notes:
        notes = [f"The file has only earlier keys of {name} on {chain_id}. They were left out."]
    elif group.active is not None and asked:
        notes.append(
            f"The network doesn't have the keys of {name} from this file. The file may be older "
            "than the last change of its keys. Look for a newer backup."
        )
    elif group.active is not None:
        notes.append(
            f"The keys of {name} could not be checked, because the network in use is not "
            f"{chain_id} or doesn't answer. Should it refuse them, look for a newer backup."
        )
    return group.active, notes


def _renewed(entry: AccountBackup, groups, password: str) -> tuple[AccountBackup, list[str]]:
    """An account that is here, with those keys of the file that the network confirms."""
    name, notes = entry.account.name, []
    try:
        entry.check_password(password)
    except WalletError:
        return entry, [
            f"{name} is here with another vault password, and the file has changed keys for it. "
            "They were left out. Open the file again with that password as --password-file."
        ]
    for (chain_id, address), (group, current) in groups.items():
        mine = entry.keys_for(chain_id, address)
        record = mine.backup(password)["record"] if mine else None
        if current is not None and current["record"] != record:
            entry = entry.with_keys(seal_keys(current, password))
        elif record not in [item["record"] for item in group.every]:
            notes.append(
                f"{name} is already here, and the file has other keys for it on {chain_id}. "
                "The network in use doesn't confirm them, so the account stays as it was."
            )
        notes += _unfinished(group, name, chain_id, current)
    return entry, notes


def _covers(entry: AccountBackup, secret: Secret) -> bool:
    """Whether an account that is here can do all that this one of the file can."""
    kinds = ("mnemonic",) if secret.kind == "mnemonic" else ("mnemonic", "private_key")
    return entry.account.kind in kinds and entry.account.address == secret.old_address


class _Accounts:
    """Sorts the accounts and keys of a file into new ones and those that are here."""

    def __init__(self, plan: Plan, entries, records, keys, password: str):
        self.plan, self.records, self.keys, self.password = plan, records, keys, password
        self.signing = [entry for entry in entries if entry.account.kind != "watch"]
        self.taken = {entry.account.name for entry in entries}

    def groups(self, addresses) -> dict[KeysOf, tuple[FileKeys, dict | None]]:
        """The keys of the file for some addresses, with the ones that the network has."""
        return {
            place: (
                group,
                group.current(self.records[place]) if place in self.records else None,
            )
            for place, group in self.keys.items()
            if place[1] in addresses
        }

    def sealed_for(self, addresses: set[str], name: str) -> list[SealedKeys] | None:
        """Keys of the file for an account that is new here."""
        sealed = []
        for place, (group, current) in self.groups(addresses).items():
            item, notes = _chosen_keys(group, name, place[0], current, place in self.records)
            self.plan.notes += notes
            sealed += [seal_keys(item, self.password)] if item else []
        return sealed or None

    def add_secret(self, secret: Secret) -> None:
        for entry in (*self.signing, *self.plan.new):
            if _covers(entry, secret):
                self.plan.here.append(entry.account.name)
                return
        name = free_name(self.taken, secret.name)
        keys = self.sealed_for(secret.addresses, name)
        self.plan.new.append(
            seal_account(
                name, secret.kind, secret.text, self.password, index=secret.index, keys=keys
            )
        )

    def add_keys_only(self, names: dict[str | None, str]) -> None:
        """Accounts of which the file has nothing but the keys for a network."""
        entries = (*self.signing, *self.plan.new)
        covered = {address for entry in entries for address in entry.addresses}
        for address in sorted({address for _chain, address in self.keys} - covered):
            name = free_name(self.taken, names.get(address, f"Account-{address[:8]}"))
            if keys := self.sealed_for({address}, name):
                account = Account(name=name, address=address, kind="keys")
                self.plan.new.append(AccountBackup(account=account, keys=keys))

    def renew(self) -> None:
        """Changed keys for the accounts that are here."""
        for entry in self.signing:
            if groups := self.groups(entry.addresses):
                self.plan.here.append(entry.account.name)
                new, notes = _renewed(entry, groups, self.password)
                self.plan.notes += notes
                self.plan.renewed += [(entry, new)] if new != entry else []


def plan_accounts(plan: Plan, file: WalletFile, entries, records, keys, password: str) -> None:
    accounts = _Accounts(plan, entries, records, keys, password)
    for secret in account_secrets(file, keys):
        accounts.add_secret(secret)
    accounts.add_keys_only(
        {entry.publicKey: _fitting_name(entry.name, "Account") for entry in file.accounts}
    )
    accounts.renew()
    plan.here = list(dict.fromkeys(plan.here))


# --- networks and tokens ------------------------------------------------------------------


def _pinned(entry: FileNetwork, name: str, pinned: set[Network]) -> tuple[str, Network]:
    """The address and identity of a network of the file."""
    try:
        url = rpc_url(entry.rpcUrl, allow_https=True)
    except WalletError as exc:
        raise WalletError(
            exc.code,
            "This wallet uses http only for a node on the same computer, and "
            f"{entry.rpcUrl} is another address.",
        ) from exc
    if entry.chainId and entry.firstBlockHash:
        return url, Network(chain_id=entry.chainId, first_block_hash=entry.firstBlockHash)
    found = [network for network in pinned if network.chain_id == entry.chainId]
    if len(found) != 1:
        raise WalletError(
            "network_unverified",
            "The file doesn't have its first block, which this wallet checks. Add it with a hash "
            f"from a source you trust: network add {name} {url} --chain-id "
            f"{entry.chainId or 'ID'} --first-block-hash HASH.",
        )
    return url, found[0]


def dollar_token(entry: FileNetwork) -> str | None:
    """The other wallets take any text here. One that names no contract gives no price."""
    try:
        return TypeAdapter(Contract).validate_python((entry.dollarToken or "").strip())
    except ValidationError:
        return None


def _saved(entry: FileNetwork, profiles: list[NetworkProfile]) -> Network | None:
    for profile in profiles:
        if profile.url == entry.rpcUrl.rstrip("/") and entry.chainId in (
            None,
            profile.network.chain_id,
        ):
            return profile.network
    return None


def plan_networks(plan: Plan, file: WalletFile, store: Store, here: Network | None, url: str):
    """Adds what can be pinned. Returns the network of each entry of the file."""
    profiles = store.entries("network", NetworkProfile)
    taken = {profile.name for profile in profiles}
    pinned = {profile.network for profile in profiles} | ({here} if here else set())
    found = dict.fromkeys(LOCAL_IDS, here) if here and url == LOCAL_RPC else {}
    for entry in file.networkPresets:
        if entry.builtin:
            continue
        if network := _saved(entry, profiles):
            found[entry.id] = network
            continue
        name = _fitting_name(entry.name, "network")
        try:
            address, network = _pinned(entry, name, pinned)
        except WalletError as exc:
            plan.notes.append(f"The network {entry.name} was left out. {exc}")
            continue
        found[entry.id] = network
        plan.networks.append(
            NetworkProfile(
                name=free_name(taken, name),
                url=address,
                network=network,
                dollar_token=dollar_token(entry),
            )
        )
    return found


def _places(contract: str, file: WalletFile) -> set[str]:
    """The entries of networks where the other wallet had this token."""
    states = (file.assetNetworkStates or {}).items()
    return {
        key
        for key, assets in states
        if assets.get(contract, {"status": "not_found"}).get("status") != "not_found"
    }


def _add_token(plan: Plan, existing: list[Token], asset: FileToken, network: Network) -> None:
    there = [token for token in (*existing, *plan.tokens) if token.network == network]
    if any(token.contract == asset.contract for token in there):
        return
    label = _fitting_name(asset.symbol or asset.name or asset.contract, "token")
    name = free_name({token.name for token in there}, label)
    plan.tokens.append(Token(name=name, contract=asset.contract, network=network))


def plan_tokens(plan: Plan, file: WalletFile, store: Store, networks: dict[str, Network]) -> None:
    existing, left = store.entries("token", Token), []
    for asset in file.watchedAssets:
        if asset.contract == "currency":
            continue
        targets = {networks[key] for key in _places(asset.contract, file) if key in networks}
        left += [] if targets else [asset.contract]
        for network in targets:
            _add_token(plan, existing, asset, network)
    if left:
        plan.notes.append(
            f"These tokens belong to networks that this wallet doesn't have: {', '.join(left)}. "
            "On such a network, add each with token watch NAME CONTRACT."
        )


def strict_chains(file: WalletFile) -> list[str]:
    """Networks that are strict. Nothing else of what the other wallet knew counts here."""
    known = file.knownChains or {}
    named = [entry.chainId for entry in file.networkPresets if entry.strictAccounts]
    return sorted(
        {chain_id for chain_id, chain in known.items() if chain.get("strict") is True}
        | {chain_id for chain_id in named if chain_id}
    )


# --- all of it ----------------------------------------------------------------------------


def plan_import(store: Store, node, file: WalletFile, password: str) -> Plan:
    plan = Plan(strict=strict_chains(file))
    try:
        keys = vault_keys(file)
        records = asyncio.run(committed_records(node, keys))
        entries = store.entries("account", AccountBackup)
        plan_accounts(plan, file, entries, records, keys, password)
        networks = plan_networks(plan, file, store, _identity(node), node.url)
        plan_tokens(plan, file, store, networks)
    except (ValueError, KeyError, TypeError, AttributeError, ValidationError) as exc:
        raise damaged(exc) from exc
    except WalletError as exc:
        raise damaged(exc) if exc.code == "invalid_account_secret" else exc
    plan.notes += _left_out(file)
    return plan


def _left_out(file: WalletFile) -> list[str]:
    notes = []
    if file.privateProfiles:
        notes.append(
            "The private XIAN in this file was left out. In the wallet that wrote it, save a "
            "backup of the private XIAN and open that with --private-out."
        )
    if file.accountVault and file.accountVault.upgrades:
        notes.append(
            "The file also has recovery keys, which this wallet doesn't hold. Keep the file in a "
            "safe place."
        )
    if file.unknown:
        notes.append(
            f"This wallet doesn't know these parts of the file: {', '.join(file.unknown)}."
        )
    return [*notes, "Contacts, connected sites and settings are never in such a file."]


def _identity(node) -> Network | None:
    try:
        return asyncio.run(node.identity())
    except WalletError, XianException, OSError:
        return None


def apply_import(store: Store, plan: Plan) -> None:
    """All or nothing."""
    with store.transaction(write=True) as db:
        for entry in plan.new:
            insert_record(db, "account", entry.account.name, entry)
        for old, new in plan.renewed:
            if not db.execute(
                "UPDATE records SET data=? WHERE namespace='account' AND name=? AND data=?",
                (new.model_dump_json(), old.account.name, old.model_dump_json()),
            ).rowcount:
                raise WalletError("account_changed", "An account changed meanwhile. Try again.")
        for profile in plan.networks:
            insert_record(db, "network", profile.name, profile)
        for token in plan.tokens:
            insert_record(db, "token", token_key(token.network, token.name), token)
        for chain_id in plan.strict:
            note_strict(db, chain_id)
