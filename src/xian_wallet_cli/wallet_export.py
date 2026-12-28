"""Everything of this wallet that the backup file of the browser and mobile wallets can hold."""

from collections import Counter
from dataclasses import dataclass

from .addresses import KnownChain
from .domain import WalletError, hybrid_sdk
from .permissions import Grant
from .profiles import NetworkProfile, Token
from .state import Store
from .vault import MAX_INDEX, AccountBackup, account_wallet, new_account

XIAN = {"contract": "currency", "name": "Xian", "symbol": "XIAN"}


@dataclass(frozen=True)
class _Opened:
    entry: AccountBackup
    # The phrase or key, unless the account has only keys for one network.
    secret: str | None
    keys: list[dict]


def _open(entry: AccountBackup, password: str) -> _Opened:
    secret = None if entry.account.kind == "keys" else entry.secret_text(password)
    return _Opened(entry, secret, [keys.backup(password) for keys in entry.keys or ()])


class _Accounts:
    """The accounts as the file lists them. It has one recovery phrase and any number of keys."""

    def __init__(self, phrase: str | None, strict: list[str]):
        self.phrase, self.strict = phrase, strict
        self.rows: list[dict] = []
        self.active: list[dict] = []
        self.taken: set[int] = set()
        self.held: set[str] = set()
        self.notes: list[str] = []

    def _add(self, name: str, address: str, key: str, number: int | None = None) -> None:
        if address in self.held:
            return
        self.held.add(address)
        # The accounts of the phrase come first, so their places are free.
        index = number
        if index is None:
            index = next(free for free in range(len(self.taken) + 1) if free not in self.taken)
        self.taken.add(index)
        row = {"index": index, "name": name, "publicKey": address, "privateKey": key}
        self.rows.append(row if number is None else {**row, "newAccountNumber": number})

    def _add_keys(self, name: str, keys: dict) -> None:
        """Keys for one network. The other wallets keep them beside the accounts."""
        place = (keys["chain_id"], keys["sender"])
        if place not in {(item["chain_id"], item["sender"]) for item in self.active}:
            self.active.append(keys)
        self._add(name, keys["sender"], keys["secret"]["ed25519_seed"])

    def add_secret(self, entry: AccountBackup, secret: str) -> None:
        """The key of an account and, for the phrase of the file, its number there."""
        from xian_py.account_master import account_backup_from_master

        account = entry.account
        key = account_wallet(account.kind, secret, account.index).private_key
        numbered = account.kind == "mnemonic" and account.index <= MAX_INDEX
        ours = numbered and secret == self.phrase
        if account.address in self.held:
            self.notes.append(f"{account.name} is in the file under the other name it has here.")
        self._add(account.name, account.address, key, account.index if ours else None)
        if not numbered:
            return
        new = new_account(secret, account.index)
        if ours:
            self.held.add(new.public_key)
            return
        for chain_id in self.strict:
            if entry.keys_for(chain_id, new.public_key) is None:
                keys = account_backup_from_master(new.master(chain_id), "active")
                self._add_keys(f"{account.name} (new)", keys)
        self.notes.append(
            f"The recovery phrase of {account.name} is not in the file, because the file holds "
            "only one. Its keys for the networks known here are. Save that phrase too: "
            f"account export-recovery {account.name} --out FILE."
        )

    def add_changed(self, item: _Opened) -> None:
        account = item.entry.account
        for keys in item.keys:
            new = keys["sender"] == account.new_address
            self._add_keys(f"{account.name} (new)" if new else account.name, keys)

    def known(self, chain_id: str, chain: KnownChain) -> dict:
        """What this wallet knows about a strict network, in the words of the others."""
        usable = {
            *chain.usable,
            *(keys["sender"] for keys in self.active if keys["chain_id"] == chain_id),
        }
        shown = {str(row["index"]): chain.shown.get(row["publicKey"]) for row in self.rows}
        return {
            "strict": True,
            "old": [row["publicKey"] for row in self.rows if row["publicKey"] in usable],
            "shown": {index: address for index, address in shown.items() if address},
            "searched": False,
        }


def _open_all(entries, password: str) -> list[_Opened]:
    """The secrets of all accounts, which need the same password."""
    opened, closed = [], []
    for entry in entries:
        try:
            opened.append(_open(entry, password))
        except WalletError as exc:
            if exc.code != "vault_locked":
                raise
            closed.append(entry.account.name)
    if closed:
        raise WalletError(
            "vault_locked",
            f"This password doesn't open {', '.join(closed)}. All accounts of the file need the "
            "same vault password. To leave them out: "
            f"{' '.join(f'--without {name}' for name in closed)}.",
        )
    return opened


def _main_phrase(opened: list[_Opened]) -> str | None:
    """The phrase with the most accounts, the first one by name among equals."""
    phrases = Counter(item.secret for item in opened if item.entry.account.kind == "mnemonic")
    return phrases.most_common(1)[0][0] if phrases else None


def _chosen(store: Store, without: list[str]) -> list[AccountBackup]:
    entries = store.entries("account", AccountBackup)
    if unknown := set(without) - {entry.account.name for entry in entries}:
        raise WalletError("record_not_found", f"No account named {', '.join(sorted(unknown))}.")
    chosen = [
        entry
        for entry in entries
        if entry.account.kind != "watch" and entry.account.name not in without
    ]
    if not chosen:
        raise WalletError("no_accounts", "This wallet has no account with a key to save.")
    return chosen


def _strict_chains(store: Store) -> dict[str, KnownChain]:
    with store.transaction() as db:
        rows = db.execute("SELECT name, data FROM records WHERE namespace='chain'").fetchall()
    known = {name: KnownChain.model_validate_json(data) for name, data in rows}
    return {name: chain for name, chain in known.items() if chain.strict}


def _networks(store: Store) -> dict:
    """Networks and tokens. The others know tokens by contract, and networks by an own ID."""
    profiles, tokens = store.entries("network", NetworkProfile), store.entries("token", Token)
    states = {
        f"cli-{profile.name}": {
            token.contract: {"status": "available"}
            for token in tokens
            if token.network == profile.network
        }
        for profile in profiles
    }
    names = {token.contract: token.name for token in tokens if token.contract != "currency"}
    with store.transaction() as db:
        row = db.execute(
            "SELECT data FROM records WHERE namespace='settings' AND name='active-network'"
        ).fetchone()
    active = NetworkProfile.model_validate_json(row[0]).name if row else None
    return {
        "networkPresets": [
            {
                "id": f"cli-{profile.name}",
                "name": profile.name,
                "chainId": profile.network.chain_id,
                "firstBlockHash": profile.network.first_block_hash,
                "rpcUrl": profile.url,
                **({"dollarToken": profile.dollar_token} if profile.dollar_token else {}),
                "allowInsecureHttp": False,
                "builtin": False,
            }
            for profile in profiles
        ],
        **({"activeNetworkId": f"cli-{active}"} if active else {}),
        "watchedAssets": [
            XIAN,
            *(
                {"contract": contract, "name": name, "symbol": name}
                for contract, name in names.items()
            ),
        ],
        "assetNetworkStates": states,
    }


def _left_out(store: Store, without: list[str]) -> list[str]:
    watched = [
        entry.account.name
        for entry in store.entries("account", AccountBackup)
        if entry.account.kind == "watch"
    ]
    notes = []
    if without:
        notes.append(f"Left out, as you asked: {', '.join(sorted(without))}.")
    if watched:
        notes.append(
            f"Watched addresses have no key and are not in the file: {', '.join(watched)}."
        )
    if store.entries("grant", Grant):
        notes.append("Grants for agents stay on this device.")
    return [
        *notes,
        "Contacts are not in the file.",
        "Neither is private XIAN. Save each of its wallets with account backup --private-wallet.",
    ]


def wallet_payload(store: Store, password: str, without: list[str]) -> tuple[dict, dict]:
    """What goes into the file, and what to tell about it."""
    hybrid_sdk()
    entries = _chosen(store, without)
    opened, strict = _open_all(entries, password), _strict_chains(store)
    phrase = _main_phrase(opened)
    accounts = _Accounts(phrase, sorted(strict))
    # The accounts of the phrase of the file come first: their numbers are their places.
    for item in sorted(opened, key=lambda item: item.secret != phrase):
        if item.secret:
            accounts.add_secret(item.entry, item.secret)
    for item in opened:
        accounts.add_changed(item)
    payload = {
        "version": 1,
        **(
            {"type": "mnemonic", "mnemonic": phrase}
            if phrase
            else {"type": "privateKey", "privateKey": accounts.rows[0]["privateKey"]}
        ),
        "accounts": sorted(accounts.rows, key=lambda row: row["index"]),
        "activeAccountIndex": accounts.rows[0]["index"],
        "knownChains": {name: accounts.known(name, chain) for name, chain in strict.items()},
        **_networks(store),
    }
    if accounts.active:
        payload["accountVault"] = {"version": 1, "active": accounts.active, "pending": []}
    told = {
        "accounts": [entry.account.name for entry in entries],
        "notes": [*accounts.notes, *_left_out(store, without)],
    }
    return payload, told
