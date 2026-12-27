"""Accounts whose keys on a strict network are not those of their phrase or old key."""

import asyncio
import json

import pytest
from test_new_accounts import (  # noqa: F401
    BOB,
    NEW,
    OLD,
    PASSWORD,
    PHRASE,
    Chain,
    schemes,
    strict_wallet,
)
from xian_py.account_master import MasterAccountTransitionDraft
from xian_py.wallet import Wallet

from xian_wallet_cli import cli, upgrade_cli
from xian_wallet_cli.payments import Offer


def draft_for(address, folder, epoch=0):
    """New keys of an address in a folder, as the upgrade and a key change save them."""
    draft = MasterAccountTransitionDraft("strict-test", address, epoch, policy_version=2)
    folder.mkdir(exist_ok=True)
    for name, text in {
        "master.json": draft.export_master_backup(PASSWORD),
        "active.json": draft.export_backup("active", PASSWORD),
    }.items():
        (folder / name).write_text(text)
        (folder / name).chmod(0o600)
    return draft.active["record"]


@pytest.fixture
def upgraded(wallet, monkeypatch):
    """An old address with new keys, by the command that the wallet itself names."""
    wallet.chain.listed = {OLD}
    wallet.restore()

    async def upgrade(_client, old, folder, _password, **_options):
        assert old.public_key == OLD
        wallet.chain.records[OLD] = draft_for(OLD, folder)
        return {"status": "completed", "address": OLD, "tx_hash": None}

    monkeypatch.setattr(upgrade_cli, "upgrade_account", upgrade)
    result = wallet.make("upgrade", "me", "--yes", "--out", wallet.path / "keys")
    assert result["status"] == "completed"
    return wallet


def test_an_upgraded_account_sends_from_the_vault(upgraded):
    row = upgraded.run("receive", "me")
    assert (row["address"], row["other_address"], "note" in row) == (OLD, NEW, False)
    assert upgraded.send()["status"] == "completed"
    # The new account of the same words is not affected.
    plan = upgraded.prepare(NEW)
    upgraded.run("submit", plan, "--approval", upgraded.approve(plan))
    assert upgraded.chain.records.keys() == {OLD, NEW}
    assert schemes(upgraded.chain)[0] != schemes(upgraded.chain)[1]


def test_the_backup_of_an_upgraded_account_has_its_keys(upgraded):
    out = upgraded.path / "backup.json"
    upgraded.run("account", "backup", "me", "--out", out)
    old = upgraded.path / "old-backup.json"
    entry = json.loads(out.read_text())
    old.write_text(json.dumps({key: entry[key] for key in entry if key != "keys"}))
    assert upgraded.make("remove", "me", "--backup", old, code=2)["code"] == "wrong_backup"
    upgraded.make("rename", "me", "again")
    upgraded.make("remove", "again", "--backup", out)
    assert upgraded.make("restore-backup", out)["address"] == OLD
    assert upgraded.send()["status"] == "completed"


def test_keys_from_a_file_come_into_the_vault(wallet):
    folder = wallet.path / "keys"
    record = draft_for(OLD, folder)
    add = ("add-keys", "saved", "--active-backup", folder / "active.json")
    assert wallet.make(*add, code=2)["code"] == "stale_keys"
    wallet.chain.records[OLD] = record
    assert wallet.make(*add)["address"] == OLD
    assert wallet.send("saved")["status"] == "completed"
    # Changed keys take the place of the old ones, and never the other way round.
    wallet.chain.records[OLD] = draft_for(OLD, wallet.path / "next", 1)
    assert wallet.approve(wallet.prepare("saved"), "saved", code=2)["code"] == "keys_replaced"
    assert wallet.make(*add, code=2)["code"] == "stale_keys"
    wallet.make("add-keys", "saved", "--active-backup", wallet.path / "next/active.json")
    assert wallet.send("saved", amount="3")["status"] == "completed"
    # They belong to one network and one address.
    wallet.restore()
    other = ("add-keys", "me", "--active-backup", folder / "active.json")
    draft_for(BOB, folder)
    assert wallet.make(*other, code=2)["code"] == "wrong_backup"
    wallet.chain = Chain(name="other-test")
    assert wallet.run("receive", "saved", code=2)["code"] == "no_address_here"


def test_the_phrase_replaces_its_own_keys(wallet):
    wallet.restore()
    authority = wallet.path / "authority.json"
    export = ("account", "export-authority", "me", "--out", authority)
    assert wallet.run(*export, code=2)["code"] == "first_transaction_needed"
    wallet.send()
    wallet.run(*export)
    change = ("change-keys", "rotate", "--account", "me", "--authority", authority, "--nonce", "1")
    folder = wallet.path / "next"
    assert wallet.make(*change, "--out", folder)["address"] == NEW
    transition = folder / "transition.json"
    record = json.loads(transition.read_text())["payload"]["kwargs"]["record"]
    sent = wallet.run("account", "submit-transition", transition, "--address", NEW)
    assert sent["status"] == "completed"
    wallet.chain.records[NEW] = record
    assert wallet.approve(wallet.prepare(), code=2)["code"] == "keys_replaced"
    wallet.make("add-keys", "me", "--active-backup", folder / "active.json")
    assert wallet.send(amount="4")["status"] == "completed"


def test_an_old_key_never_signs_on_a_strict_network(wallet):
    wallet.chain.listed = {OLD}
    wallet.restore()
    key = wallet.path / "key"
    key.write_text(Wallet.from_mnemonic(PHRASE, account_index=0).private_key)
    key.chmod(0o600)
    plan = wallet.prepare()
    args = ("approve", plan, "--key-file", key, "--yes", "--out", wallet.path / "x")
    assert wallet.run(*args, code=2)["code"] == "upgrade_required"


def test_activity_shows_every_address_of_an_account(upgraded):
    upgraded.send()
    plan = upgraded.prepare(NEW)
    upgraded.run("submit", plan, "--approval", upgraded.approve(plan))
    rows = upgraded.run("activity", "--account", "me")["activity"]
    assert {row["sender"] for row in rows} == {OLD, NEW}


def test_an_x402_payment_needs_an_earlier_transaction(wallet, monkeypatch):
    async def nonce(*_args):
        return 0

    monkeypatch.setattr("xian_wallet_cli.payments.payment_nonce", nonce)
    wallet.restore()
    offer = Offer(
        network=asyncio.run(wallet.chain.identity()), url="http://127.0.0.1:8012/report",
        asset="currency", amount="0.25", pay_to=BOB, settlement="x402_settlement", sender=NEW,
        expires_at=cli.now() + 180,
    )  # fmt: skip
    file = wallet.path / "offer.json"
    file.write_text(offer.model_dump_json())
    pay = ("x402", "approve", file, "--account", "me", "--yes", "--out", wallet.path / "paid",
           "--password-file", wallet.path / "pw")  # fmt: skip
    assert wallet.run(*pay, code=2)["code"] == "first_transaction_needed"
    wallet.send()
    assert wallet.run(*pay)["offer_id"] == offer.offer_id
