"""The backup file of the whole wallet, which the browser, mobile and this wallet share.

The files in fixtures/wallet-files were written by the code of the other two wallets."""

import base64
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_new_accounts import BOB, NEW, OLD, PASSWORD, PHRASE, strict_wallet  # noqa: F401
from test_replaced_keys import draft_for
from xian_py.account import AccountWallet
from xian_py.account_master import account_backup_from_master, create_account_master
from xian_py.wallet import Wallet

from xian_wallet_cli import wallet_file
from xian_wallet_cli.addresses import KnownChain, remember_strict
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.permissions import Grant
from xian_wallet_cli.profiles import NetworkProfile
from xian_wallet_cli.upgrade_cli import open_active
from xian_wallet_cli.vault import AccountBackup
from xian_wallet_cli.wallet_file import MAX_BYTES, open_wallet_file, seal_wallet_file

FILES = Path(__file__).parent / "fixtures/wallet-files"
FILE_PASSWORD = "password of the file"
KEY = "11" * 32
HASH = "A" * 64


@pytest.fixture
def other(wallet):
    """A wallet beside a file: `other.write` changes a real one, `other.load` opens it."""
    secret = wallet.path / "file-pw"
    secret.write_text(FILE_PASSWORD)
    secret.chmod(0o600)

    def payload(name="browser"):
        return open_wallet_file((FILES / f"{name}.json").read_text(), FILE_PASSWORD).model_dump(
            exclude_unset=True
        )

    def write(value, name="changed.json"):
        path = wallet.path / name
        path.write_text(seal_wallet_file(value, FILE_PASSWORD))
        return path

    def load(path, **options):
        return wallet.make("restore-backup", path, "--backup-password-file", secret, **options)

    def save(*args, **options):
        out = wallet.path / f"wallet-{len(list(wallet.path.iterdir()))}.json"
        answer = wallet.make(
            "backup", "--all", "--out", out, "--backup-password-file", secret, *args, **options
        )
        if options.get("code"):
            return answer
        return answer, open_wallet_file(out.read_text(), FILE_PASSWORD), out

    vars(wallet).update(payload=payload, write=write, load=load, save=save)
    return wallet


def facts_of(name):
    return json.loads((FILES / f"{name}.facts.json").read_text())


def meet(wallet, name):
    """The network of that wallet, as it was when its file was written."""
    facts = facts_of(name)
    wallet.chain.listed, wallet.chain.records = set(facts["listed"]), facts["records"]
    return facts


def state_of(wallet):
    with wallet.store.transaction() as db:
        return db.execute("SELECT * FROM records ORDER BY namespace, name").fetchall()


def entry_of(wallet, name):
    return wallet.store.read("account", name, AccountBackup)


def says(answer, *words):
    return [note for note in answer["notes"] if all(word in note for word in words)]


@pytest.mark.parametrize(
    ("name", "names"),
    [
        ("browser", ["Account-1", "Holiday-Fund", "Account-3", "Account-4", "Hybrid-account"]),
        ("phone", ["Account-1", "Savings", "Account-3", "Account-4", "Hybrid-account"]),
    ],
)
def test_a_file_of_another_wallet_brings_every_account(other, name, names):
    facts = meet(other, name)
    answer = other.load(FILES / f"{name}.json")
    roles = ("imported", "new", "changed", "old", "foreign")
    assert {row["name"]: row["address"] for row in answer["accounts"]} == {
        account: facts[role] for account, role in zip(names, roles, strict=True)
    }
    assert answer["already_here"] == []
    # The new account, the one with changed keys and the one that has only its keys all pay.
    for account in (names[1], names[2], names[4]):
        assert other.send(account)["status"] == "completed"
    assert not says(answer, "not checked")


def test_its_other_things_come_where_this_wallet_has_them(other):
    meet(other, "browser")
    answer = other.load(FILES / "browser.json")
    assert other.store.read("chain", "strict-test", KnownChain).strict
    # Its network has no first block in the file, so a person has to pin it.
    assert says(answer, "My node", "network add My-node https://node.example")
    assert says(answer, "Contacts")
    # The other wallet saw this token on its own local node, which is the one in use here.
    assert answer["tokens"] == ["GLD"]
    known = NetworkProfile(
        name="mine",
        url="http://127.0.0.1:1",
        network=Network(chain_id="home", first_block_hash=HASH),
    )
    other.store.add("network", "mine", known)
    value = other.payload()
    value["networkPresets"] = [
        {"id": "a", "name": "Home!", "rpcUrl": "https://node.example/", "chainId": "home"},
        {"id": "b", "name": "mine", "rpcUrl": "http://127.0.0.1:1", "chainId": "home"},
        {"id": "d", "name": "same node", "rpcUrl": "http://127.0.0.1:1", "chainId": "another"},
        {"id": "local-node", "name": "own", "rpcUrl": "http://127.0.0.1:26657", "builtin": True},
        {"id": "c", "name": "lan", "rpcUrl": "http://192.168.1.5", "chainId": "home"},
    ]
    value["assetNetworkStates"] = {
        "a": {"con_gold": {"status": "available"}, "currency": {"status": "available"}},
        "b": {"con_gold": {"status": "not_found"}},
        "gone": {"con_silver": {"status": "available"}},
    }
    value["watchedAssets"].append({"contract": "con_silver"})
    again = other.load(other.write(value))
    assert (again["accounts"], len(again["already_here"])) == ([], 5)
    assert again["networks"] == ["Home"]
    assert says(again, "lan", "http") and says(again, "same node", "--chain-id another")
    assert not says(again, "network own")
    assert other.store.read("network", "Home", NetworkProfile).network == known.network
    assert again["tokens"] == ["GLD"] and says(again, "con_silver", "token watch")
    assert [
        (token["name"], token["contract"], token["network"]["chain_id"])
        for token in other.run("token", "list")["tokens"]
    ] == [("GLD", "con_gold", "home"), ("GLD", "con_gold", "strict-test")]
    # Nothing twice, however often the file is opened.
    before = state_of(other)
    third = other.load(other.write(value, "again.json"))
    assert (third["networks"], third["tokens"], state_of(other)) == ([], [], before)


def test_accounts_that_are_here_stay_as_they_are(other):
    meet(other, "browser")
    value = other.payload()
    (other.path / "key").write_text(KEY)
    (other.path / "key").chmod(0o600)
    other.make("import-key", "Holiday-Fund", "--key-file", other.path / "key")
    other.run("account", "watch", "Account-3", facts_of("browser")["new"])
    # A watched address has no key, so it doesn't stand for the account of the file.
    other.run("account", "watch", "old", facts_of("browser")["old"])
    other.run("account", "watch", "hybrid", facts_of("browser")["foreign"])
    before = {name: entry_of(other, name) for name in ("Holiday-Fund", "Account-3")}
    answer = other.load(other.write(value))
    assert answer["already_here"] == ["Holiday-Fund"]
    assert len(answer["accounts"]) == 4
    assert "Holiday-Fund-2" in [row["name"] for row in answer["accounts"]]
    assert "Account-3-2" in [row["name"] for row in answer["accounts"]]
    for name, entry in before.items():
        assert entry_of(other, name) == entry


def test_changed_keys_reach_an_account_that_is_here_only_if_the_network_has_them(other):
    facts = meet(other, "browser")
    value = other.payload()
    (other.path / "words").write_text(value["mnemonic"])
    (other.path / "words").chmod(0o600)
    changed = facts["changed"]
    records, other.chain.records = other.chain.records, {}
    other.make("restore", "mine", "--mnemonic-file", other.path / "words", "--index", 1)
    before = entry_of(other, "mine")
    answer = other.load(FILES / "browser.json")
    assert says(answer, "mine", "keys")
    assert entry_of(other, "mine") == before
    other.chain.records = records
    other.chain.up = False
    assert says(other.load(FILES / "browser.json"), "mine", "keys")
    assert entry_of(other, "mine") == before
    other.chain.up = True
    answer = other.load(FILES / "browser.json")
    assert answer["new_keys"] == ["mine"] and not says(answer, "stays as it was")
    assert entry_of(other, "mine").keys_for("strict-test", changed)
    assert other.send("mine")["status"] == "completed"
    # An older file never takes them back.
    other.chain.records[changed] = draft_for(changed, other.path / "next", 2)
    other.make("add-keys", "mine", "--active-backup", other.path / "next/active.json")
    now = entry_of(other, "mine")
    assert says(other.load(FILES / "browser.json"), "mine", "keys")
    assert entry_of(other, "mine") == now


def test_an_account_with_another_vault_password_keeps_its_keys(other):
    facts = meet(other, "browser")
    (other.path / "words").write_text(other.payload()["mnemonic"])
    (other.path / "words").chmod(0o600)
    add = ("restore", "mine", "--mnemonic-file", other.path / "words", "--index", 1)
    other.run("account", *add, "--password-file", other.path / "other")
    before = entry_of(other, "mine")
    answer = other.load(FILES / "browser.json")
    assert says(answer, "mine", "another vault password")
    assert entry_of(other, "mine") == before
    assert facts["changed"] in before.addresses


def test_keys_that_nobody_could_check_are_named(other):
    meet(other, "browser")
    other.chain.up = False
    answer = other.load(FILES / "browser.json")
    assert len(says(answer, "could not be checked")) == 2
    assert says(answer, "Hybrid-account") and says(answer, "Account-3")
    meet(other, "browser")
    other.chain.up = True
    assert other.send("Account-3")["status"] == "completed"


def test_another_network_says_nothing_about_the_keys(other):
    meet(other, "browser")
    other.chain.name, other.chain.url = "elsewhere", "http://127.0.0.1:9"
    answer = other.load(FILES / "browser.json")
    assert len(says(answer, "could not be checked", "strict-test")) == 2
    # It is not the local node of the other wallet either.
    assert says(answer, "con_gold", "token watch") and answer["tokens"] == []


def test_the_old_key_of_a_phrase_does_not_stand_for_its_account(other):
    (other.path / "key").write_text(Wallet.from_mnemonic(PHRASE, account_index=0).private_key)
    (other.path / "key").chmod(0o600)
    other.make("import-key", "key", "--key-file", other.path / "key")
    value = {"version": 1, "type": "mnemonic", "mnemonic": PHRASE,
             "accounts": [{"index": 0, "name": "words", "newAccountNumber": 0}]}  # fmt: skip
    rows = other.load(other.write(value))["accounts"]
    assert [(row["name"], row["address"]) for row in rows] == [("words", NEW)]


def test_a_file_older_than_the_last_key_change_says_so(other):
    facts = meet(other, "browser")
    foreign = facts["foreign"]
    other.chain.records[foreign] = draft_for(foreign, other.path / "next", 2)
    answer = other.load(FILES / "browser.json")
    assert says(answer, "Hybrid-account", "older")
    refused = other.approve(other.prepare("Hybrid-account"), "Hybrid-account", code=2)
    assert refused["code"] == "keys_replaced"


def test_an_open_key_change_is_taken_up_once_the_network_has_it(other):
    master = create_account_master("strict-test", OLD, 0, policy_version=2)
    value = {
        "version": 1,
        "type": "mnemonic",
        "mnemonic": PHRASE,
        "accounts": [{"index": 0, "name": "one", "publicKey": OLD, "newAccountNumber": 0}],
        "accountVault": {
            "version": 1,
            "active": [],
            "pending": [],
            "upgrades": [{"master": master, "saved": True}],
        },
    }
    other.chain.listed = {OLD}
    file = other.write(value)
    answer = other.load(file)
    assert says(answer, "one", "not finished")
    assert entry_of(other, "one").keys is None
    other.chain.records[OLD] = master["record"]
    assert other.load(file)["new_keys"] == ["one"]
    assert other.send("one")["status"] == "completed"


def test_keys_of_an_open_change_beside_the_active_ones_are_named(other):
    facts = meet(other, "browser")
    value = other.payload()
    foreign = facts["foreign"]
    draft_for(foreign, other.path / "next", 2)
    candidate = open_active(other.path / "next/active.json", PASSWORD)
    value["accountVault"]["pending"] = [{"candidate": candidate, "transaction": {}}]
    answer = other.load(other.write(value))
    assert says(answer, "Hybrid-account", "not finished", "Keep the file")
    # The account is here now. The change is done, and the same file has the new keys.
    assert says(other.load(other.path / "changed.json"), "Hybrid-account", "not finished")
    other.chain.records[foreign] = candidate["record"]
    done = other.load(other.path / "changed.json")
    assert done["new_keys"] == ["Hybrid-account"] and not says(done, "not finished")
    assert other.send("Hybrid-account")["status"] == "completed"
    # Then these are the earlier keys, which nobody needs anymore.
    value["accountVault"] = {"version": 1, "active": [], "retained": [candidate]}
    value["accounts"] = value["accounts"][:1]
    other.make("remove", "Hybrid-account", "--without-backup", foreign)
    other.chain.records[foreign] = draft_for(foreign, other.path / "last", 3)
    assert says(other.load(other.write(value)), "only earlier keys", foreign[:8])


def test_a_file_makes_a_network_only_stricter(other):
    value = other.payload()
    address = value["accounts"][0]["publicKey"]
    other.chain.policy = None
    value["knownChains"] = {
        "strict-test": {
            "strict": False,
            "old": [address],
            "shown": {"0": address},
            "searched": True,
        },
        "elsewhere": {"strict": True, "old": [address], "shown": {"0": address}, "searched": True},
        "odd": {"strict": "yes"},
    }
    value["networkPresets"] = [
        {
            "id": "x",
            "name": "x",
            "rpcUrl": "https://x.example",
            "chainId": "x",
            "strictAccounts": True,
        }
    ]
    remember_strict(other.store, "strict-test")
    other.load(other.write(value))
    chains = {n: json.loads(d) for space, n, d in state_of(other) if space == "chain"}
    empty = {"strict": True, "usable": [], "shown": {}, "searched": []}
    # Which addresses work on a strict network is something only a network can say.
    assert chains == {"strict-test": empty, "elsewhere": empty, "x": empty}


@pytest.mark.parametrize("name", ["browser", "phone"])
def test_files_from_before_account_numbers_open(other, name):
    value = other.payload(name)
    words = value["mnemonic"]
    value = {
        "version": 1,
        "type": "mnemonic",
        "mnemonic": words,
        "accounts": [{"index": n, "name": f"Account {n + 1}"} for n in (0, 1)],
    }
    answer = other.load(other.write(value))
    assert [(row["kind"], row["index"], row["address"]) for row in answer["accounts"]] == [
        ("mnemonic", n, AccountWallet.from_mnemonic(words, n).public_key) for n in (0, 1)
    ]


def test_a_phrase_without_an_account_of_its_own_still_comes_in(other):
    value = {"version": 1, "type": "mnemonic", "mnemonic": PHRASE,
             "accounts": [{"index": 5, "name": "key", "privateKey": KEY}]}  # fmt: skip
    rows = other.load(other.write(value))["accounts"]
    assert [(row["name"], row["kind"]) for row in rows] == [
        ("key", "private_key"), ("Recovery-phrase", "mnemonic")
    ]  # fmt: skip


def test_a_number_that_belongs_to_another_key_loses_neither(other):
    account = {"index": 5, "name": "both", "privateKey": KEY, "newAccountNumber": 0}
    value = {"version": 1, "type": "mnemonic", "mnemonic": PHRASE, "accounts": [account]}
    other.load(other.write(value))
    assert entry_of(other, "both").account.new_address == NEW
    assert entry_of(other, "both-2").account.address == Wallet(KEY).public_key


def test_a_file_with_one_key_opens(other):
    account = {"index": 0, "name": "Account 1"}
    value = {
        "version": 1,
        "type": "privateKey",
        "privateKey": "0x" + KEY.upper(),
        "accounts": [account],
    }
    other.chain.policy = None
    rows = other.load(other.write(value))["accounts"]
    assert [row["address"] for row in rows] == [Wallet(KEY).public_key]


def test_what_this_wallet_cannot_hold_is_said(other):
    value = other.payload()
    value["privateProfiles"] = [{"name": "p"}]
    value["news"] = 1
    value["accounts"][0]["colour"] = "red"
    answer = other.load(other.write(value))
    assert says(answer, "private XIAN")
    assert says(answer, "colour, news")


def broken(change):
    def made(other):
        value = other.payload()
        change(value)
        return other.write(value)

    return made


def wrapped(change):
    def made(other):
        value = json.loads((FILES / "browser.json").read_text())
        change(value)
        path = other.path / "changed.json"
        path.write_text(json.dumps(value))
        return path

    return made


def flip(value):
    raw = bytearray(base64.b64decode(value["ciphertext"]))
    raw[100] ^= 1
    value["ciphertext"] = base64.b64encode(raw).decode()


def add_recovery_keys(value):
    master = create_account_master("strict-test", policy_version=2)
    value["accountVault"]["active"].append(account_backup_from_master(master, "recovery"))


DAMAGED = {
    "no accounts": broken(lambda v: v.update(accounts=[])),
    "no accounts at all": broken(lambda v: v.pop("accounts")),
    "another version": broken(lambda v: v.update(version=2)),
    "a kind nobody knows": broken(lambda v: v.update(type="other")),
    "wrong words": broken(lambda v: v.update(mnemonic="legal winner thank")),
    "an address of another key": broken(lambda v: v["accounts"][0].update(publicKey=BOB)),
    "a key of another address": broken(lambda v: v["accounts"][4].update(privateKey=KEY)),
    "no key": broken(lambda v: v.update(mnemonic=None, accounts=[{"index": 0, "name": "x"}])),
    "an index of text": broken(lambda v: v["accounts"][0].update(index="0")),
    "a key that is none": broken(lambda v: v["accounts"][0].update(privateKey="1234")),
    "a record of other keys": broken(
        lambda v: v["accountVault"]["active"][0]["secret"].update(ed25519_seed=KEY)
    ),
    "recovery keys as keys for daily use": broken(
        lambda v: v["accountVault"]["active"][0].update(role="recovery")
    ),
    "keys to replace the others as keys for daily use": broken(add_recovery_keys),
    "the last of many is damaged": broken(lambda v: v["accountVault"]["active"][1].pop("record")),
    "a snapshot of old versions": broken(lambda v: v.update(shieldedStateSnapshots=[])),
    "other bytes": wrapped(flip),
    "a version that hides the keys": wrapped(lambda v: v.update(version=2)),
    "a weak password hash": wrapped(lambda v: v["encryption"].update(iterations=1000)),
    "an endless password hash": wrapped(lambda v: v["encryption"].update(iterations=10**9)),
    "a short nonce": wrapped(lambda v: v["encryption"].update(iv="AAAA")),
    "no base64": wrapped(lambda v: v.update(ciphertext="?")),
    "another cipher": wrapped(lambda v: v["encryption"].update(algorithm="none")),
}


@pytest.mark.parametrize("damage", DAMAGED)
def test_a_damaged_file_changes_nothing(other, damage):
    meet(other, "browser")
    other.restore()
    file, before = DAMAGED[damage](other), state_of(other)
    assert other.load(file, code=2)["code"] == "invalid_backup"
    assert state_of(other) == before


def test_a_file_that_is_quick_to_guess_is_refused(other):
    value, salt, iv = json.loads((FILES / "browser.json").read_text()), b"s" * 16, b"i" * 12
    key = hashlib.pbkdf2_hmac("sha256", FILE_PASSWORD.encode(), salt, 1000, 32)
    clear = json.dumps(other.payload()).encode()
    value["encryption"].update(
        iterations=1000, salt=base64.b64encode(salt).decode(), iv=base64.b64encode(iv).decode()
    )
    value["ciphertext"] = base64.b64encode(AESGCM(key).encrypt(iv, clear, None)).decode()
    path = other.path / "quick.json"
    path.write_text(json.dumps(value))
    assert other.load(path, code=2)["code"] == "invalid_backup"


def test_an_oversized_or_nested_file_changes_nothing(other):
    path = other.path / "large.json"
    path.write_text(" " * (MAX_BYTES + 1))
    assert "16 MiB" in other.load(path, code=2)["message"]
    for text in ("[" * 100_000, "\xff", ""):
        path.write_bytes(text.encode("latin-1"))
        assert other.load(path, code=2)["code"] in ("invalid_document", "invalid_input")
    path.write_text(seal_wallet_file(other.payload(), FILE_PASSWORD))
    assert state_of(other) == []


def test_a_wrong_password_is_said_plainly(other):
    refused = other.make("restore-backup", FILES / "browser.json", code=2)
    assert refused["code"] == "invalid_backup"
    assert refused["message"].startswith("That password is not right")
    assert state_of(other) == []


def test_one_password_for_both_is_enough(other):
    file = other.path / "same.json"
    file.write_text(seal_wallet_file(other.payload(), PASSWORD))
    assert len(other.make("restore-backup", file)["accounts"]) == 5
    assert entry_of(other, "Account-1").unlock(PASSWORD)


def test_an_import_that_fails_late_leaves_nothing(other, monkeypatch):
    from xian_wallet_cli import wallet_import

    def full(*_args):
        raise WalletError("duplicate_name", "taken meanwhile")

    monkeypatch.setattr(wallet_import, "note_strict", full)
    assert other.load(FILES / "browser.json", code=2)["code"] == "duplicate_name"
    assert state_of(other) == []


def test_a_file_of_all_accounts_brings_them_back(other):
    facts = meet(other, "browser")
    other.load(FILES / "browser.json")
    other.run("contact", "add", "bob", BOB)
    other.run("account", "watch", "eyes", BOB)
    profile = NetworkProfile(
        name="home", url="https://node.example",
        network=Network(chain_id="strict-test", first_block_hash=HASH), dollar_token="con_usd",
    )  # fmt: skip
    other.store.add("network", "home", profile)
    other.run("token", "watch", "gold", "con_gold")
    grant = Grant(
        name="shop", account="Account-1", sender=BOB, network=profile.network, recipient=BOB,
        contract="currency", tx_limit="1", total_limit="1", max_chi=1, total_chi=1,
        expires_at=1, token_hash=HASH,
    )  # fmt: skip
    other.store.add("grant", "shop", grant)
    answer, file, path = other.save()
    assert says(answer, "Grants")
    # Changed keys of an account are no second account.
    assert len(answer["accounts"]) == len(file.accounts) == 5
    assert says(answer, "eyes") and says(answer, "Contacts") and says(answer, "private XIAN")
    assert [a.newAccountNumber for a in file.accounts if a.newAccountNumber is not None] == [0, 1]
    assert file.knownChains["strict-test"]["strict"] is True
    rows = {row["name"]: row["address"] for row in other.run("account", "list")["accounts"]}
    del rows["eyes"]
    with other.store.transaction(write=True) as db:
        db.execute("DELETE FROM records")
    back = other.load(path)
    assert {row["name"]: row["address"] for row in back["accounts"]} == rows
    assert (back["networks"], back["tokens"]) == (["home"], ["gold"])
    assert other.store.read("network", "home", NetworkProfile) == profile
    for name in ("Holiday-Fund", "Account-3", "Hybrid-account"):
        assert other.send(name)["status"] == "completed"
    assert facts["foreign"] in rows.values()


def test_what_is_known_about_networks_goes_along(other):
    facts = meet(other, "browser")
    other.load(FILES / "browser.json")
    remember_strict(other.store, "strict-too")
    other.chain.policy, other.chain.name = None, "free"
    other.run("account", "list")
    known = other.save()[1].knownChains
    # What the other wallets don't find here, they ask the network.
    assert known.keys() == {"strict-test", "strict-too"}
    assert known["strict-too"] == {"strict": True, "old": [], "shown": {}, "searched": False}
    assert {k: known["strict-test"][k] for k in ("strict", "searched")} == {
        "strict": True, "searched": False
    }  # fmt: skip
    old = {facts["imported"], facts["old"], facts["changed"], facts["foreign"]}
    assert set(known["strict-test"]["old"]) <= old
    assert {facts["imported"], facts["old"], facts["foreign"]} <= set(known["strict-test"]["old"])
    shown = known["strict-test"]["shown"]
    assert (shown["0"], shown["1"]) == (facts["new"], facts["changed"])


def test_a_file_that_does_not_open_again_is_not_written(other, monkeypatch):
    other.restore()
    seal = wallet_file.seal_wallet_file
    monkeypatch.setattr(wallet_file, "seal_wallet_file", lambda value, _pw: seal(value, "x" * 12))
    assert other.save(code=2)["code"] == "invalid_backup"
    assert not list(other.path.glob("wallet-*.json"))


def test_accounts_of_a_second_phrase_go_along_with_their_keys(other):
    other.make("create", "first")
    other.make("derive", "first", "first-1", "--index", 1)
    other.restore("second")
    answer, file, path = other.save()
    assert says(answer, "second", "recovery phrase", "export-recovery")
    assert file.mnemonic != PHRASE
    with other.store.transaction(write=True) as db:
        db.execute("DELETE FROM records")
    back = other.load(path)
    # The network learns such keys with the first transaction, so they are as good as current.
    assert not says(back, "Look for a newer backup")
    assert NEW in {row["address"] for row in other.run("account", "list")["accounts"]}
    assert other.send(NEW_NAME)["status"] == "completed"
    assert other.chain.records.keys() == {NEW}


NEW_NAME = "second-new"


def test_an_account_with_another_password_is_left_out_only_by_name(other):
    other.restore()
    make = ("account", "create", "hers", "--password-file", other.path / "other")
    other.run(*make)
    refused = other.save(code=2)
    assert "hers" in refused["message"] and "--without hers" in refused["message"]
    assert not list(other.path.glob("wallet-*.json"))
    answer, file, _path = other.save("--without", "hers")
    assert answer["accounts"] == ["me"] and says(answer, "hers")
    assert len(file.accounts) == 1
    assert other.save("--without", "nobody", code=2)["code"] == "record_not_found"


def test_an_account_with_two_names_is_in_the_file_once(other):
    other.make("create", "me")
    other.make("derive", "me", "myself", "--index", 0)
    answer, file, _path = other.save()
    assert [account.name for account in file.accounts] == ["me"]
    assert says(answer, "myself", "other name")


def test_nothing_to_save_is_an_error(other):
    other.run("account", "watch", "eyes", BOB)
    assert other.save(code=2)["code"] == "no_accounts"
    other.restore()
    refused = other.make("backup", "me", "--all", "--out", other.path / "x", code=2)
    assert refused["code"] == "invalid_options"
    refused = other.make("backup", "me", "--without", "x", "--out", other.path / "x", code=2)
    assert refused["code"] == "invalid_options"


def test_a_short_file_password_is_refused(other):
    other.restore()
    (other.path / "file-pw").write_text("short")
    assert other.save(code=2)["code"] == "weak_password"
    assert not list(other.path.glob("wallet-*.json"))


def test_the_file_of_one_account_still_opens(other):
    other.restore()
    out = other.path / "one.json"
    other.run("account", "backup", "me", "--out", out)
    other.make("remove", "me", "--backup", out)
    assert other.make("restore-backup", out)["address"] == NEW


def test_the_file_of_the_whole_wallet_is_a_copy_too(other):
    other.restore()
    _answer, _file, out = other.save()
    password = ("--backup-password-file", other.path / "file-pw")
    assert other.make("remove", "me", "--backup", out, code=2)["code"] == "invalid_backup"
    other.make("create", "later")
    refused = other.make("remove", "later", "--backup", out, *password, code=2)
    assert refused["code"] == "wrong_backup"
    # The single key opens the old address of the account, but not the one of the phrase.
    (other.path / "key").write_text(Wallet.from_mnemonic(PHRASE).private_key)
    (other.path / "key").chmod(0o600)
    other.make("import-key", "key", "--key-file", other.path / "key")
    _answer, _file, only_key = other.save("--without", "me", "--without", "later")
    refused = other.make("remove", "me", "--backup", only_key, *password, code=2)
    assert refused["code"] == "wrong_backup"
    other.make("remove", "me", "--backup", out, *password)
    other.make("remove", "key", "--backup", only_key, *password)


def test_a_person_reads_the_notes_as_lines(other):
    meet(other, "browser")
    args = ("account", "restore-backup", FILES / "browser.json")
    passwords = (
        "--backup-password-file",
        other.path / "file-pw",
        "--password-file",
        other.path / "pw",
    )
    text = other.invoke(*args, *passwords).output
    assert "Contacts" in text and "Notes  [" not in text
