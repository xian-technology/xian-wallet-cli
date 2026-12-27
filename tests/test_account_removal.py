"""Renaming and removing accounts: no key may get lost by accident."""

import json
from types import SimpleNamespace

import pytest
from conftest import OldNetwork
from typer.testing import CliRunner
from xian_py.wallet import Wallet

from xian_wallet_cli import cli
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.permissions import Grant, replace_account
from xian_wallet_cli.state import Store
from xian_wallet_cli.vault import AccountBackup, seal_account

OWNER, OTHER = Wallet("11" * 32), Wallet("22" * 32)
PASSWORD, OLDER = "temporary testing password", "another testing password"


@pytest.fixture(scope="module")
def sealed():
    return {
        "me": seal_account("me", "private_key", OWNER.private_key, PASSWORD),
        "copy": seal_account("me", "private_key", OWNER.private_key, OLDER),
        "other": seal_account("me", "private_key", OTHER.private_key, PASSWORD),
    }


@pytest.fixture
def wallet(tmp_path, sealed, monkeypatch):
    class Node(OldNetwork):
        async def identity(self):
            return Network(chain_id="wallet-test", first_block_hash="A" * 64)

    monkeypatch.setattr(cli, "Rpc", lambda _url: Node())
    store = Store(tmp_path / "home")
    store.add("account", "me", sealed["me"])
    store.add("grant", "daily", grant("daily", OWNER.public_key))
    store.add("grant", "others", grant("others", OTHER.public_key, account="other"))

    def private_file(name, text):
        path = tmp_path / name
        path.write_text(text)
        path.chmod(0o600)
        return str(path)

    def run(*args, code=0):
        result = CliRunner().invoke(cli.app, ["--home", str(store.home), "--json", *args])
        assert result.exit_code == code, result.output
        answer = json.loads(result.output)
        return answer["error"] if code else answer["data"]

    backups = {name: private_file(name, entry.model_dump_json()) for name, entry in sealed.items()}
    passwords = {text: private_file(text[:7], text) for text in (PASSWORD, OLDER)}
    return SimpleNamespace(store=store, run=run, backups=backups, passwords=passwords)


def grant(name, sender, account="me"):
    return Grant(
        name=name, account=account, sender=sender, recipient="ab" * 32, contract="currency",
        network=Network(chain_id="wallet-test", first_block_hash="A" * 64), tx_limit="1",
        total_limit="1", max_chi=1_000, total_chi=1_000, expires_at=cli.now() + 60,
        token_hash="C" * 64,
    )  # fmt: skip


def names(wallet):
    return [entry.account.name for entry in wallet.store.entries("account", AccountBackup)]


def test_a_renamed_account_still_signs(wallet):
    password = ("--password-file", wallet.passwords[PASSWORD])
    data = wallet.run("account", "rename", "me", "savings", *password)
    assert (data["name"], data["address"]) == ("savings", OWNER.public_key)
    assert names(wallet) == ["savings"]
    entry = wallet.store.read("account", "savings", AccountBackup)
    assert entry.unlock(PASSWORD).public_key == OWNER.public_key
    # What the owner has allowed stays allowed.
    assert wallet.store.read("grant", "daily", Grant).account == "savings"
    assert wallet.store.read("grant", "others", Grant).account == "other"
    # A backup made before still restores the account under its old name.
    wallet.run("account", "restore-backup", wallet.backups["me"], *password)
    assert names(wallet) == ["me", "savings"]


def test_a_rename_that_fails_changes_nothing(wallet):
    wrong = ("--password-file", wallet.passwords[OLDER])
    assert wallet.run("account", "rename", "me", "new", *wrong, code=2)["code"] == "vault_locked"
    right = ("--password-file", wallet.passwords[PASSWORD])
    assert wallet.run("account", "rename", "me", "a b", *right, code=2)["code"] == "invalid_input"
    wallet.run("account", "watch", "friend", OTHER.public_key)
    error = wallet.run("account", "rename", "me", "friend", *right, code=2)
    assert error["code"] == "duplicate_name"
    assert names(wallet) == ["friend", "me"]
    assert wallet.store.read("grant", "daily", Grant).account == "me"
    assert wallet.run("account", "rename", "gone", "x", code=2)["code"] == "record_not_found"


def test_a_watched_address_needs_no_password(wallet):
    wallet.run("account", "watch", "friend", OTHER.public_key)
    wallet.run("account", "rename", "friend", "bob")
    assert names(wallet) == ["bob", "me"]
    assert wallet.run("account", "remove", "bob")["removed"] == "bob"
    assert names(wallet) == ["me"]


def test_never_removes_the_only_copy_silently(wallet):
    error = wallet.run("account", "remove", "me", code=2)
    assert error["code"] == "backup_required"
    assert "--backup" in error["message"] and "--without-backup" in error["message"]
    assert names(wallet) == ["me"]


@pytest.mark.parametrize(
    "backup, password, code",
    [("me", PASSWORD, None), ("copy", OLDER, None), ("copy", PASSWORD, "vault_locked"),
     ("other", PASSWORD, "wrong_backup")],
)  # fmt: skip
def test_removes_after_the_backup_has_proven_itself(wallet, backup, password, code):
    args = ("account", "remove", "me", "--backup", wallet.backups[backup], "--password-file",
            wallet.passwords[password])  # fmt: skip
    if code:
        assert wallet.run(*args, code=2)["code"] == code
        assert names(wallet) == ["me"]
        return
    assert wallet.run(*args)["removed"] == "me"
    assert names(wallet) == []
    # Restoring the account must not bring back what an agent was allowed.
    assert [item.name for item in wallet.store.entries("grant", Grant)] == ["others"]


def test_a_watched_address_is_no_backup(wallet):
    path = wallet.store.home / "watch.json"
    watch = {"account": {"name": "me", "address": OWNER.public_key, "kind": "watch"}}
    path.write_text(json.dumps(watch))
    path.chmod(0o600)
    error = wallet.run("account", "remove", "me", "--backup", str(path), "--password-file",
                       wallet.passwords[PASSWORD], code=2)  # fmt: skip
    assert error["code"] == "watch_only" and names(wallet) == ["me"]


def test_without_a_backup_only_its_full_address_confirms(wallet):
    args = ("account", "remove", "me", "--without-backup")
    for text in ("yes", "me", OTHER.public_key):
        assert wallet.run(*args, text, code=2)["code"] == "wrong_address"
    assert names(wallet) == ["me"]
    both = (*args, OWNER.public_key, "--backup", wallet.backups["me"])
    assert wallet.run(*both, code=2)["code"] == "invalid_options"
    assert wallet.run(*args, OWNER.public_key)["removed"] == "me"
    assert names(wallet) == []


def test_what_was_sent_stays_known(wallet):
    from test_staking import add_activity

    from xian_wallet_cli.activity import Activity

    add_activity(wallet.store, "pending", sender=OWNER.public_key)
    wallet.run("account", "remove", "me", "--without-backup", OWNER.public_key)
    assert len(wallet.store.entries("activity", Activity)) == 1


def test_a_renamed_phrase_account_keeps_its_place(wallet):
    phrase = " ".join(["abandon"] * 11 + ["about"])
    entry = seal_account("third", "mnemonic", phrase, PASSWORD, index=3)
    wallet.store.add("account", "third", entry)
    data = wallet.run(
        "account", "rename", "third", "new", "--password-file", wallet.passwords[PASSWORD]
    )
    assert (data["index"], data["address"]) == (3, entry.account.address)


def test_an_account_that_changed_meanwhile_stays(wallet, sealed):
    with pytest.raises(WalletError, match="Try again"):
        replace_account(wallet.store, sealed["copy"], None)
    assert names(wallet) == ["me"]
    assert len(wallet.store.entries("grant", Grant)) == 2
