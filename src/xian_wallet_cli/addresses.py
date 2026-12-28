"""Which address an account has on the network in use.

An account of a recovery phrase has two: the Ed25519 one of all networks so far, and the new one
that a strict network needs. What was learned about a network stays, so that no later answer
makes the wallet show an address that nobody could use there."""

import asyncio
from dataclasses import dataclass, field

from pydantic import Field
from xian_py.exception import XianException

from .chain import current_authority
from .domain import Address, Document, Network, WalletError
from .staking import read_amount
from .state import Store
from .vault import (
    MAX_INDEX,
    Account,
    AccountBackup,
    account_wallet,
    new_account,
    seal_account,
)

WAITING = "Your address appears here as soon as the wallet has reached the network once."
UNCHECKED = (
    "The network has not confirmed this address yet. You can share it. The wallet checks it as "
    "soon as it reaches the network."
)
UNMET = "The wallet has not reached this network yet. Try again as soon as it is connected."
NONE = (
    "This key has no XIAN on this network, and its address can't be used here. "
    "Create a new account: it is free and ready at once."
)
ODD = (
    "The node of this network gives odd answers about accounts. Your address stays as it was. "
    "Use another node before you send."
)
UNPROVEN = (
    "The network has not seen this address yet. If it is from before the network required new "
    "accounts, nobody can use it here. Ask its owner before you send."
)
# How many unused accounts of a phrase end the search for used ones, and the most it brings back.
AHEAD, MOST = 5, 20


class KnownChain(Document):
    """What the wallet learned about one chain ID."""

    # Never turns back: XIAN sent to an old address there could not be moved.
    strict: bool
    # Addresses that a strict chain knows, or that were shown there before it was strict.
    usable: list[Address] = Field(default_factory=list)
    # What was shown last for an account, by its first address. None: it has no address there.
    shown: dict[Address, Address | None] = Field(default_factory=dict)
    # Accounts whose recovery phrase was searched there.
    searched: list[Address] = Field(default_factory=list)


class LastChain(Document):
    """The chain that a node without a pinned network had last."""

    chain_id: str


class MadeHere(Document):
    """An account whose phrase this wallet made, so no network can know it from elsewhere."""

    address: Address


@dataclass(frozen=True)
class Here:
    """The network in use, as far as it is known, and what it means for accounts."""

    chain_id: str | None = None
    chain: KnownChain | None = None
    made_here: frozenset[str] = field(default_factory=frozenset)
    odd: bool = False

    def _usable(self, entry: AccountBackup) -> list[str]:
        account = entry.account
        if account.kind == "watch":
            return [account.address]
        protected = entry.keys_for(self.chain_id, account.address) is not None
        if account.kind == "keys":
            return [account.address] if protected else []
        if self.chain is None:
            return []
        return self._strict(account, protected) if self.chain.strict else [account.address]

    def _strict(self, account: Account, protected: bool) -> list[str]:
        if account.address not in self.chain.shown and account.address not in self.made_here:
            return []
        old = [account.address] if protected or account.address in self.chain.usable else []
        return old + ([account.new_address] if account.new_address else [])

    def addresses(self, entry: AccountBackup) -> list[str]:
        """The addresses that work here, the one to show first."""
        shown = self.chain.shown.get(entry.account.address) if self.chain else None
        return sorted(self._usable(entry), key=lambda address: address != shown)

    def _looked(self, entry: AccountBackup) -> bool:
        return self.chain is not None and entry.account.address in self.chain.shown

    def unchecked(self, entry: AccountBackup) -> str | None:
        """The new address, which its owner may share before the network confirmed it.

        Nothing is signed or asked for it yet: an old network would use another one."""
        return None if self.addresses(entry) or self._looked(entry) else entry.account.new_address

    def missing(self, entry: AccountBackup) -> WalletError:
        """Why this account has no address to use here."""
        account = entry.account
        if account.kind == "keys":
            return WalletError("no_address_here", "This account belongs to another network.")
        if self.unchecked(entry):
            return WalletError("address_unknown", UNMET)
        if account.kind == "mnemonic" and account.index <= MAX_INDEX:
            return WalletError(
                "search_required",
                "An older version of the wallet made this account. Get its new address "
                f"once with your password: account search {account.name}.",
            )
        if not self._looked(entry):
            return WalletError("address_unknown", ODD if self.odd else WAITING)
        return WalletError("no_address_here", NONE)

    def notes(self, entry: AccountBackup) -> list[str]:
        account, shown = entry.account, self.addresses(entry)
        notes = [ODD] if self.odd else []
        if self.unchecked(entry):
            return [*notes, UNCHECKED]
        if not shown:
            return notes or [str(self.missing(entry))]
        if self.chain is None or not self.chain.strict or account.kind == "keys":
            return notes
        if account.kind == "watch":
            return notes if account.address in self.chain.usable else [*notes, UNPROVEN]
        return notes + self._advice(entry, shown[0])

    def _advice(self, entry: AccountBackup, shown: str) -> list[str]:
        """What the owner of an account on a strict network still has to do."""
        account, advice = entry.account, []
        if shown == account.address and not entry.keys_for(self.chain_id, shown):
            advice.append(
                "Protect this account before you send from it: account upgrade "
                f"{account.name} --out FOLDER. If it already has new keys, add them with "
                f"account add-keys {account.name}."
            )
        unsearched = account.address not in {*self.chain.searched, *self.made_here}
        if account.kind == "mnemonic" and unsearched:
            advice.append(
                "Older addresses of this phrase were not looked for here yet: "
                f"account search {account.name}."
            )
        return advice

    def row(self, entry: AccountBackup) -> dict:
        """The account as commands show it."""
        account, addresses = entry.account, self.addresses(entry)
        row = {
            "name": account.name,
            "address": addresses[0] if addresses else self.unchecked(entry),
            "kind": account.kind,
            "index": account.index,
        }
        if addresses[1:]:
            row["other_address"] = addresses[1]
        if notes := self.notes(entry):
            row["note"] = " ".join(notes)
        return row


def _read(db, namespace: str, name: str, model):
    row = db.execute(
        "SELECT data FROM records WHERE namespace=? AND name=?", (namespace, name)
    ).fetchone()
    return model.model_validate_json(row[0]) if row else None


def _write(db, namespace: str, name: str, value: Document) -> None:
    db.execute(
        "INSERT OR REPLACE INTO records VALUES (?, ?, ?)",
        (namespace, name, value.model_dump_json()),
    )


def remember_strict(store: Store, chain_id: str) -> None:
    """Take note that a network is strict before any node says so."""
    with store.transaction(write=True) as db:
        note_strict(db, chain_id)


def note_strict(db, chain_id: str) -> None:
    known = _read(db, "chain", chain_id, KnownChain) or KnownChain(strict=False)
    _write(db, "chain", chain_id, _turned_strict(known) if not known.strict else known)


def _turned_strict(known: KnownChain) -> KnownChain:
    # Addresses in use before the chain was strict stay in sight, behind the new ones.
    return KnownChain(strict=True, usable=[*known.usable, *known.shown])


def remembered(store: Store, node, *, chain_id: str | None = None, odd: bool = False) -> Here:
    """What is known without asking anybody."""
    with store.transaction() as db:
        if chain_id is None and node.expected is not None:
            chain_id = node.expected.chain_id
        if chain_id is None and (last := _read(db, "last-chain", node.url, LastChain)):
            chain_id = last.chain_id
        chain = _read(db, "chain", chain_id, KnownChain) if chain_id else None
        made = db.execute("SELECT name FROM records WHERE namespace='made-here'").fetchall()
    return Here(chain_id, chain, frozenset(name for (name,) in made), odd)


async def _known_address(node, network: Network, address: str) -> bool:
    """Whether a strict network can let this old address move its XIAN."""
    listed = await node.state("_accounts", "legacy", address)
    if listed is True:
        return True
    authority = await current_authority(node, network, address)
    return authority is not None and authority.record is not None


@dataclass(frozen=True)
class Answer:
    """What a node says about its network and some accounts."""

    chain_id: str
    strict: bool
    # Old addresses that work there.
    usable: list[str]


async def _ask(store: Store, node, entries: list[AccountBackup]) -> Answer:
    network = await node.identity()
    policy = await node.state("_accounts", "policy")
    if not isinstance(policy, dict) or policy.get("version") != 2:
        return Answer(network.chain_id, False, [])
    known = remembered(store, node, chain_id=network.chain_id).chain
    sure = known.usable if known and known.strict else []
    usable = [
        entry.account.address
        for entry in entries
        if entry.account.address not in sure
        and await _known_address(node, network, entry.account.address)
    ]
    return Answer(network.chain_id, True, usable)


async def look(store: Store, node, entries: list[AccountBackup]) -> Here:
    """Ask the network about these accounts, and keep what it says.

    Whoever can't be asked changes nothing: then the answer is what was known before."""
    try:
        answer = await _ask(store, node, entries)
    except WalletError, XianException, OSError:
        # Whatever is wrong with the node, the command itself says so when it needs it.
        return remembered(store, node)
    chain_id = answer.chain_id
    with store.transaction(write=True) as db:
        _write(db, "last-chain", node.url, LastChain(chain_id=chain_id))
        known = _read(db, "chain", chain_id, KnownChain) or KnownChain(strict=answer.strict)
        odd = known.strict and not answer.strict
        if not odd:
            _write(db, "chain", chain_id, _learned(known, answer, entries))
    return remembered(store, node, chain_id=chain_id, odd=odd)


def _learned(known: KnownChain, answer: Answer, entries: list[AccountBackup]) -> KnownChain:
    if answer.strict and not known.strict:
        known = _turned_strict(known)
    usable = sorted({*known.usable, *answer.usable})
    shown = dict(known.shown)
    for entry in entries:
        # An address that was shown once stays the one to show.
        if entry.account.kind != "watch" and shown.get(entry.account.address) is None:
            shown[entry.account.address] = _first_choice(entry, answer, known.strict)
    return known.model_copy(update={"usable": usable, "shown": shown})


def _first_choice(entry: AccountBackup, answer: Answer, strict: bool) -> str | None:
    old = entry.account.address
    if not strict or old in answer.usable or entry.keys_for(answer.chain_id, old):
        return old
    return entry.account.new_address


async def address_here(store: Store, node, entry: AccountBackup) -> str:
    """The address of this account on the network in use."""
    here = await look(store, node, [entry])
    addresses = here.addresses(entry)
    if not addresses:
        raise here.missing(entry)
    return addresses[0]


# --- the accounts of a recovery phrase ------------------------------------------------


async def _in_groups(check, items: list, size: int = 20) -> list:
    """The items that pass, without flooding the node."""
    found = []
    for start in range(0, len(items), size):
        group = items[start : start + size]
        answers = await asyncio.gather(*map(check, group))
        found += [item for item, passed in zip(group, answers, strict=True) if passed]
    return found


async def find_accounts(node, phrase: str) -> tuple[list[int], list]:
    """The numbers of new accounts that were used, and the wallets of old addresses that work."""
    from xian_py.upgrade import old_wallets

    olds = await asyncio.to_thread(old_wallets, phrase)
    async with node.client as client:

        async def works(address: str) -> bool:
            return (
                await client.get_state("_accounts", "legacy", address) is True
                or await client.get_state("_accounts", "records", address) is not None
            )

        async def used(number: int) -> bool:
            account = await asyncio.to_thread(new_account, phrase, number)
            address = account.public_key
            balance = await client.get_state("currency", "balances", address)
            return await client.get_state("_accounts", "records", address) is not None or (
                balance is not None and read_amount(balance) != "0"
            )

        found = await _in_groups(works, list(olds))
        numbers, start = [], 0
        while len(numbers) < MOST:
            some = await _in_groups(used, list(range(start, start + AHEAD)))
            if not some:
                break
            numbers += some
            start = some[-1] + 1
    return numbers, [olds[address] for address in found]


def free_name(taken: set[str], wanted: str) -> str:
    base, number = wanted[:40], 1
    name = base
    while name in taken:
        number += 1
        name = f"{base}-{number}"
    taken.add(name)
    return name


def found_entries(entry, phrase, password, numbers, olds, existing) -> list[AccountBackup]:
    """Vault entries for what was found and is not in the vault yet."""
    own = {account_wallet("mnemonic", phrase, n).public_key: n for n in range(MOST)}
    numbers = {*numbers, *(own[old.public_key] for old in olds if old.public_key in own)}
    others = [old for old in olds if old.public_key not in own]
    have = {item.account.address for item in existing}
    taken = {item.account.name for item in existing}
    base = entry.account.name
    new = []
    for number in sorted(numbers):
        if account_wallet("mnemonic", phrase, number).public_key not in have:
            name = free_name(taken, f"{base}-{number}")
            new.append(seal_account(name, "mnemonic", phrase, password, index=number))
    for old in others:
        if old.public_key not in have:
            name = free_name(taken, f"{base}-old")
            new.append(seal_account(name, "private_key", old.private_key, password))
    return new


def remember_made_here(store: Store, address: str) -> None:
    with store.transaction(write=True) as db:
        _write(db, "made-here", address, MadeHere(address=address))


def mark_searched(store: Store, chain_id: str, addresses: list[str]) -> None:
    with store.transaction(write=True) as db:
        known = _read(db, "chain", chain_id, KnownChain)
        searched = sorted({*known.searched, *addresses})
        _write(db, "chain", chain_id, known.model_copy(update={"searched": searched}))


def same_phrase(store: Store, source: str, address: str) -> None:
    """What is known about the phrase of one account holds for another account of it."""
    with store.transaction(write=True) as db:
        if _read(db, "made-here", source, MadeHere):
            _write(db, "made-here", address, MadeHere(address=address))
        rows = db.execute("SELECT name, data FROM records WHERE namespace='chain'").fetchall()
        for chain_id, data in rows:
            known = KnownChain.model_validate_json(data)
            if source in known.searched:
                searched = sorted({*known.searched, address})
                _write(db, "chain", chain_id, known.model_copy(update={"searched": searched}))
