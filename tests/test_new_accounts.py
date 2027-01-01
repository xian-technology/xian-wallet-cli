"""Accounts that are free and ready at once, also on networks with strict accounts."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from conftest import paid_policy
from nacl.pwhash import argon2id
from textual.widgets import Input, TabbedContent
from typer.testing import CliRunner
from xian_accounts.hybrid import AccountRecord, account_address
from xian_py.account import AccountWallet
from xian_py.exception import XianException
from xian_py.upgrade import old_wallets
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import agent_cli, cli
from xian_wallet_cli.activity import goes_back, known_authority, remember_authority
from xian_wallet_cli.addresses import UNCHECKED, find_accounts
from xian_wallet_cli.chain import Finality
from xian_wallet_cli.dashboard import WalletApp
from xian_wallet_cli.domain import (
    AccountAuthority,
    Approval,
    Network,
    WalletError,
    active_signer_for,
    read_proposal,
    verify_approval,
)
from xian_wallet_cli.permissions import Request, decide, enqueue
from xian_wallet_cli.state import Store
from xian_wallet_cli.vault import AccountBackup, new_mnemonic

VECTOR = json.loads((Path(__file__).parent / "fixtures/account.json").read_text())
PHRASE = VECTOR["phrase"]
NEW = VECTOR["accounts"][0]["address"]
OLD = Wallet.from_mnemonic(PHRASE, account_index=0).public_key
STRICT = {"version": 2, "transition_chi": 1000, "enrollment_open": True}
BOB = "ab" * 32
REAL_COST = {n: getattr(argon2id, f"{n}_MODERATE") for n in ("OPSLIMIT", "MEMLIMIT")}
PASSWORD = "a long test password"


def document_of(transaction):
    return json.loads(transaction.json_bytes)


class Chain:
    """A network with its accounts, as far as the wallet asks for it."""

    def __init__(self, policy=STRICT, name="strict-test"):
        self.client, self.url, self.expected = self, "http://127.0.0.1:1", None
        self.policy, self.name = policy, name
        self.listed, self.records, self.balances, self.sent = set(), {}, {}, []
        self.up, self.nonces, self.lose = True, {}, False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def identity(self):
        if not self.up:
            raise XianException("down")
        return Network(chain_id=self.name, first_block_hash="A" * 64)

    async def get_fee_policy(self):
        return paid_policy(500)

    async def state(self, contract, variable, *keys):
        if not self.up:
            raise XianException("down")
        match contract, variable:
            case "_accounts", "policy":
                return self.policy
            case "_accounts", "legacy":
                return True if keys[0] in self.listed else None
            case "_accounts", "records":
                return self.records.get(keys[0])
            case "currency", "balances":
                return self.balances.get(keys[0])
        raise AssertionError((contract, variable, keys))

    get_state = state

    async def call(self, contract, function, kwargs, **_options):
        assert (contract, function) == ("con_nameservice", "primary_name")
        return None

    async def has_function(self, _contract, _function):
        return False

    async def balance(self, address, contract="currency"):
        return str(self.balances.get(address, 0))

    async def nonce(self, sender):
        return self.nonces.get(sender, 0)

    async def estimate(self, _call):
        return 300

    async def lookup(self, tx_hash):
        return next((self.receipt(tx) for tx in self.sent if tx.tx_hash == tx_hash), None)

    def receipt(self, transaction):
        return Finality(tx_hash=transaction.tx_hash, status="completed", height=1, chi_used=300)

    async def broadcast(self, transaction):
        document = document_of(transaction)
        sender, auth = document["payload"]["sender"], document["metadata"].get("auth")
        if self.policy is not None:
            if "record" in auth:
                assert account_address(AccountRecord.from_dict(auth["record"])) == sender
                assert self.records.get(sender) in (None, auth["record"])
                self.records[sender] = auth["record"]
            assert sender in self.records
        self.nonces[sender] = document["payload"]["nonce"] + 1
        self.sent.append(transaction)

    async def wait(self, tx_hash, _seconds):
        return None if self.lose else await self.lookup(tx_hash)


@pytest.fixture(name="wallet")
def strict_wallet(tmp_path, monkeypatch):
    store = Store(tmp_path / "home")
    for name, text in {"pw": PASSWORD, "phrase": PHRASE, "other": "another long password"}.items():
        (tmp_path / name).write_text(text + "\n")
        (tmp_path / name).chmod(0o600)
    state = SimpleNamespace(store=store, path=tmp_path, chain=Chain())
    # The real cost of a password makes these tests ten times as slow.
    for limit in ("OPSLIMIT", "MEMLIMIT"):
        cost = getattr(argon2id, f"{limit}_MIN")
        monkeypatch.setattr(argon2id, f"{limit}_MODERATE", cost)
    monkeypatch.setattr(cli, "Rpc", lambda *_args, **_options: state.chain)

    def invoke(*args):
        return CliRunner().invoke(cli.app, ["--home", str(store.home), *map(str, args)])

    def run(*args, code=0):
        result = invoke("--json", *args)
        assert result.exit_code == code, result.output
        answer = json.loads(result.output)
        return answer["error"] if code == 2 else answer["data"]

    def make(*args, code=0):
        return run("account", *args, "--password-file", tmp_path / "pw", code=code)

    def restore(name="me", **options):
        return make("restore", name, "--mnemonic-file", tmp_path / "phrase", **options)

    def prepare(sender="me", amount="1", code=0):
        out = tmp_path / f"{len(list(tmp_path.iterdir()))}.plan"
        data = run("send", "--from", sender, "--to", BOB, "--amount", amount, "--out", out,
                   code=code)  # fmt: skip
        return data if code else out

    def approve(plan, name="me", code=0):
        out = plan.with_suffix(".approval")
        answer = run("approve", plan, "--account", name, "--password-file", tmp_path / "pw",
                     "--yes", "--out", out, code=code)  # fmt: skip
        return answer if code else out

    def send(sender="me", **options):
        plan = prepare(sender, **options)
        return run("submit", plan, "--approval", approve(plan, sender))

    vars(state).update(invoke=invoke, run=run, make=make, restore=restore,
                       prepare=prepare, approve=approve, send=send)  # fmt: skip
    return state


def schemes(chain):
    return [document_of(tx)["metadata"]["auth"]["scheme"] for tx in chain.sent]


def test_the_twelve_words_give_the_address_of_the_other_wallets(wallet):
    for account in VECTOR["accounts"]:
        name = f"a{account['index']}"
        assert wallet.restore(name)["address"] == NEW if account["index"] == 0 else True
        if account["index"]:
            made = wallet.make("derive", "a0", name, "--index", account["index"])
            assert made["address"] == account["address"]


def test_a_created_account_has_its_address_at_once_and_simply_sends(wallet):
    made = wallet.make("create", "me")
    assert set(made) == {"name", "address", "kind", "index"}
    assert wallet.run("receive", "me")["address"] == made["address"]
    wallet.make("export-recovery", "me", "--out", wallet.path / "words")
    phrase = (wallet.path / "words").read_text()
    assert AccountWallet.from_mnemonic(phrase).public_key == made["address"]
    for _ in range(3):
        assert wallet.send()["status"] == "completed"
    first, second, _ = schemes(wallet.chain)
    assert (first != second, wallet.chain.records.keys()) == (True, {made["address"]})
    # The wallet asked for nothing else and spoke of nothing else.
    text = wallet.invoke("receive", "me").output.lower()
    assert not [word for word in ("regist", "hybrid", "epoch", "key") if word in text]


def test_two_quick_first_transactions_both_carry_the_keys(wallet):
    wallet.restore()
    plans = [wallet.prepare()]
    wallet.chain.nonces[NEW] = 1
    plans.append(wallet.prepare(amount="2"))
    for plan, proof in [(plan, wallet.approve(plan)) for plan in plans]:
        assert wallet.run("submit", plan, "--approval", proof)
    assert len(set(schemes(wallet.chain))) == 1


def test_signs_the_first_transaction_without_a_node(wallet):
    wallet.restore()
    plan = wallet.prepare()
    wallet.chain.up = False
    proof = wallet.approve(plan)
    wallet.chain.up = True
    assert wallet.run("submit", plan, "--approval", proof)["status"] == "completed"
    assert wallet.chain.records.keys() == {NEW}


def test_what_the_network_said_last_counts_without_a_node(wallet):
    wallet.restore()
    wallet.send()
    # The network has the keys now, which approving the second payment shows to the wallet.
    wallet.send()
    plan = wallet.prepare()
    wallet.chain.up = False
    proof = Approval.model_validate_json(wallet.approve(plan).read_text())
    assert proof.version == "xian-wallet-hybrid-approval-v1"
    # An old key never takes the place of the new ones.
    known, network = Store(wallet.store.home), read_proposal(plan).network
    with known.transaction(write=True) as db:
        assert known_authority(db, network, NEW).record
        with pytest.raises(WalletError) as refused:
            remember_authority(db, network, NEW, None)
    assert refused.value.code == "missing_authority"


def test_an_answer_about_keys_never_goes_back(wallet):
    network = Network(chain_id="strict-test", first_block_hash="A" * 64)
    first, stranger = (AccountWallet(seed * 32).public_record for seed in ("77", "78"))

    def answer(record, version=2):
        policy = {**STRICT, "version": version}
        return AccountAuthority(network=network, sender=NEW, policy=policy, record=record)

    none, one, two = answer(None), answer(first), answer({**stranger, "epoch": 1})
    for earlier, later in ((none, one), (one, one), (one, two), (answer(first, 1), one)):
        assert not goes_back(earlier, later)
    for earlier, later in (
        (one, none),
        (two, one),
        (one, answer(stranger)),
        (one, answer(first, 1)),
    ):
        assert goes_back(earlier, later)


def approved(wallet):
    wallet.restore()
    plan = wallet.prepare()
    return plan, read_proposal(plan), Approval.model_validate_json(wallet.approve(plan).read_text())


def test_the_approval_binds_the_keys_of_the_first_transaction(wallet):
    path, plan, proof = approved(wallet)
    stranger = AccountWallet("77" * 32).public_record
    changes = (
        {"record": stranger},
        {"record": None},
        {"record": {**proof.record, "epoch": 1}},
        {"record": {**proof.record, "recovery": stranger["recovery"]}},
        {"version": "xian-wallet-hybrid-approval-v1", "record": None},
        {"version": "xian-wallet-hybrid-approval-v1"},
        {"transaction_signature": proof.approval_signature},
        {"approval_signature": proof.transaction_signature},
        {"tx_hash": "B" * 64},
    )
    for change in changes:
        forged = path.with_name("forged.json")
        forged.write_text(json.dumps({**proof.model_dump(), **change}))
        assert wallet.run("submit", path, "--approval", forged, code=2), change
    other = plan.model_copy(update={"expires_at": plan.expires_at - 1})
    path.write_text(other.model_dump_json())
    forged.write_text(json.dumps({**proof.model_dump(), "proposal_id": other.proposal_id}))
    assert wallet.run("submit", path, "--approval", forged, code=2)
    assert wallet.chain.sent == []


def test_keys_of_another_account_or_network_never_sign(wallet):
    wallet.restore()
    plan = read_proposal(wallet.prepare())
    authority = AccountAuthority(network=plan.network, sender=NEW, policy=STRICT, record=None)
    own = AccountWallet.from_mnemonic(PHRASE)
    assert active_signer_for(plan, own.on_chain("strict-test"), authority)
    neighbour = AccountWallet.from_mnemonic(PHRASE, 1).on_chain("strict-test")
    for signer in (own.on_chain("elsewhere"), neighbour):
        with pytest.raises(WalletError) as refused:
            active_signer_for(plan, signer, authority)
        assert refused.value.code == "authority_mismatch"


def test_the_later_form_is_not_taken_for_the_first(wallet):
    wallet.restore()
    wallet.chain.records[NEW] = AccountWallet.from_mnemonic(PHRASE).public_record
    plan = wallet.prepare()
    proof = Approval.model_validate_json(wallet.approve(plan).read_text())
    assert (proof.version, proof.record) == ("xian-wallet-hybrid-approval-v1", None)
    opening = proof.model_copy(
        update={"version": "xian-wallet-opening-approval-v1", "record": wallet.chain.records[NEW]}
    )
    with pytest.raises(WalletError, match="signature"):
        verify_approval(read_proposal(plan), opening)
    # The network forgot the keys: this approval can't bring them.
    wallet.chain.records.clear()
    plan.with_suffix(".approval").write_text(proof.model_dump_json())
    refused = wallet.run("submit", plan, "--approval", plan.with_suffix(".approval"), code=2)
    assert refused["code"] == "missing_authority"


def test_a_phrase_whose_keys_were_replaced_says_so(wallet):
    wallet.restore()
    plan = wallet.prepare()
    wallet.chain.records[NEW] = {**AccountWallet("77" * 32).public_record, "epoch": 1}
    refused = wallet.approve(plan, code=2)
    assert refused["code"] == "keys_replaced" and "backup file" in refused["message"]


def test_a_network_without_strict_accounts_stays_as_it_was(wallet):
    wallet.chain.policy = None
    assert wallet.restore()["address"] == OLD
    assert wallet.send()["status"] == "completed"
    assert "auth" not in document_of(wallet.chain.sent[0])["metadata"]


@pytest.mark.parametrize("known", ["listed", "records"])
def test_an_old_address_that_works_here_comes_first(wallet, known):
    if known == "listed":
        wallet.chain.listed = {OLD}
    else:
        wallet.chain.records = {OLD: AccountWallet("77" * 32).public_record}
    made = wallet.restore()
    assert (made["address"], made["other_address"]) == (OLD, NEW)
    # The new account of the same words is still there, by its address.
    wallet.chain.balances[NEW] = 5
    assert wallet.run("balance", NEW)["amount"] == "5"
    plan = wallet.prepare(NEW)
    assert wallet.run("submit", plan, "--approval", wallet.approve(plan))["status"] == "completed"


def test_an_old_address_must_be_protected_before_it_sends(wallet):
    wallet.chain.listed = {OLD}
    assert wallet.restore()["note"].startswith("Protect this account")
    assert wallet.approve(wallet.prepare(), code=2)["code"] == "upgrade_required"


def test_an_address_that_nobody_could_use_is_never_shown(wallet):
    wallet.path.joinpath("key").write_text("11" * 32)
    wallet.path.joinpath("key").chmod(0o600)
    made = wallet.make("import-key", "raw", "--key-file", wallet.path / "key")
    assert made["address"] is None and "Create a new account" in made["note"]
    address = Wallet("11" * 32).public_key
    for args in (("receive", "raw"), ("balance", "raw"), ("account", "list")):
        assert address not in wallet.invoke(*args).output
    assert wallet.run("receive", "raw", code=2)["code"] == "no_address_here"


def test_the_address_can_be_shared_before_the_first_contact(wallet):
    wallet.chain.up = False
    made, received = wallet.restore(), wallet.run("receive", "me")
    for row in (made, received, wallet.run("account", "list")["accounts"][0]):
        assert row["address"] == NEW and row["note"] == UNCHECKED
    assert "\u2588" in wallet.invoke("receive", "me", "--qr").output
    # An old network would use another address, so nothing is asked or signed for this one yet.
    assert wallet.run("balance", "me", code=2)["code"] == "address_unknown"
    # Somebody paid it before the network ever heard of it.
    wallet.chain.up = True
    wallet.chain.balances[NEW] = 5
    assert wallet.run("balance", "me")["amount"] == "5"
    assert wallet.send()["status"] == "completed"
    assert document_of(wallet.chain.sent[0])["payload"]["sender"] == NEW
    assert UNCHECKED not in wallet.invoke("receive", "me").output
    # The network is known by now, and a phrase that was just made can't have an old address there.
    wallet.chain.up = False
    assert "note" not in wallet.make("create", "second")
    # One from elsewhere could.
    wallet.path.joinpath("phrase").write_text(new_mnemonic())
    assert wallet.restore("third")["note"] == UNCHECKED


def test_a_key_without_a_phrase_waits_for_the_network(wallet):
    wallet.chain.up = False
    wallet.path.joinpath("key").write_text("11" * 32)
    wallet.path.joinpath("key").chmod(0o600)
    made = wallet.make("import-key", "raw", "--key-file", wallet.path / "key")
    assert made["address"] is None and "as soon as the wallet has reached" in made["note"]


def test_strict_stays_strict(wallet):
    assert wallet.restore()["address"] == NEW
    for policy in (None, {"version": 1, "transition_chi": 1, "enrollment_open": False}):
        wallet.chain.policy = policy
        assert wallet.run("receive", "me")["address"] == NEW
        assert "odd answers" in wallet.invoke("receive", "me").output
        assert OLD not in wallet.invoke("account", "list").output
        assert wallet.make("create", f"n{policy is None}")["address"] is not None


def test_what_is_known_about_a_network_counts_before_the_first_answer(wallet):
    wallet.chain.policy = None
    wallet.run("network", "add", "main", "http://127.0.0.1:1", "--chain-id", "strict-test",
               "--first-block-hash", "A" * 64, "--strict-accounts")  # fmt: skip
    wallet.run("network", "use", "main")
    assert wallet.restore()["address"] in (NEW, None)
    assert OLD not in wallet.invoke("receive", "me").output


def test_the_shown_address_never_changes_by_itself(wallet):
    assert wallet.restore()["address"] == NEW
    wallet.chain.listed = {OLD}
    (row,) = [wallet.run("receive", "me")]
    assert (row["address"], row["other_address"]) == (NEW, OLD)


def test_a_network_that_becomes_strict_keeps_the_old_address_in_sight(wallet):
    wallet.chain.policy = None
    assert wallet.restore()["address"] == OLD
    wallet.chain.policy = STRICT
    row = wallet.run("receive", "me")
    assert (row["address"], row["other_address"]) == (NEW, OLD)


def test_each_network_has_its_own_answer(wallet):
    strict, wallet.chain = wallet.chain, Chain(None, "old-test")
    assert wallet.restore()["address"] == OLD
    wallet.chain = strict
    assert wallet.run("receive", "me")["address"] == NEW


def test_restoring_finds_every_old_address_and_used_account(wallet):
    olds = [a for a in old_wallets(PHRASE) if a != OLD]
    second = VECTOR["accounts"][1]["address"]
    wallet.chain.listed = {olds[0], olds[7]}
    wallet.chain.balances[second] = 3
    made = wallet.restore()
    rows = wallet.run("account", "list")["accounts"]
    assert made["address"] == NEW
    assert set(made["found"]) == {row["name"] for row in rows} - {"me"}
    assert {olds[0], olds[7], second} <= {row["address"] for row in rows}
    assert wallet.make("search", "me")["found"] == []


def test_the_search_goes_on_behind_every_used_account(wallet):
    def used(numbers):
        addresses = [AccountWallet.from_mnemonic(PHRASE, n).public_key for n in numbers]
        wallet.chain.balances = dict.fromkeys(addresses, 1)
        return asyncio.run(find_accounts(wallet.chain, PHRASE))[0]

    # Five unused ones in a row end it, and so do twenty used ones.
    assert used([0, 3, 8, 14]) == [0, 3, 8]
    assert used(range(25)) == list(range(20))


def test_found_accounts_take_free_names(wallet):
    wallet.make("create", "me-old")
    olds = [address for address in old_wallets(PHRASE) if address != OLD]
    numbered = [Wallet.from_mnemonic(PHRASE, account_index=n).public_key for n in range(20)]
    wallet.chain.listed = set([address for address in olds if address not in numbered][:2])
    assert sorted(wallet.restore()["found"]) == ["me-old-2", "me-old-3"]


def test_only_what_an_account_needs_is_noted(wallet):
    wallet.path.joinpath("key").write_text("11" * 32)
    wallet.path.joinpath("key").chmod(0o600)
    old = Wallet("11" * 32).public_key
    wallet.chain.up = False
    wallet.run("account", "watch", "bob", BOB)
    assert "note" not in wallet.run("account", "list")["accounts"][0]
    wallet.chain.up, wallet.chain.listed = True, {old}
    # A single key has no other addresses to look for.
    note = wallet.make("import-key", "raw", "--key-file", wallet.path / "key")["note"]
    assert note.startswith("Protect") and "search" not in note
    wallet.chain = Chain(None, "old-test")
    assert "note" not in wallet.restore()


@pytest.mark.parametrize("online", [True, False])
def test_accounts_of_released_vaults_get_their_new_address(wallet, monkeypatch, online):
    for limit in ("OPSLIMIT", "MEMLIMIT"):
        monkeypatch.setattr(argon2id, f"{limit}_MODERATE", REAL_COST[limit])
    wallet.restore()
    released = json.loads((Path(__file__).parent / "fixtures/vault-0.6.json").read_text())
    text = json.dumps(released, separators=(",", ":"))
    with wallet.store.transaction(write=True) as db:
        db.execute("DELETE FROM records")
        db.execute(
            "INSERT INTO records VALUES ('account','me',?)",
            (text,),
        )
    assert AccountBackup.model_validate(released).unlock(PASSWORD).public_key == OLD
    wallet.chain.up = online
    refused = wallet.run("receive", "me", code=2)
    assert refused["code"] == "search_required" and "account search me" in refused["message"]
    # The new address comes from the phrase alone.
    assert wallet.make("search", "me")["address"] == NEW
    assert wallet.run("receive", "me")["address"] == NEW


def test_the_inbox_and_a_grant_sign_for_a_new_account(wallet):
    from xian_wallet_cli.agent_cli import signed_decision, signer_of
    from xian_wallet_cli.chain import signing_state
    from xian_wallet_cli.permissions import authorize

    wallet.restore()
    plan = read_proposal(wallet.prepare())
    enqueue(wallet.store, plan)
    entry = wallet.store.read("account", "me", AccountBackup)
    result = signed_decision(wallet.store, lambda: wallet.chain, plan, entry, PASSWORD)
    assert isinstance(result, Request) and result.approval.record is not None
    assert verify_approval(plan, result.approval).tx_hash == result.approval.tx_hash

    token = wallet.path / "grant"
    grant = wallet.run("grant", "create", "daily", "--account", "me", "--recipient", BOB,
                       "--tx-limit", "5", "--total-limit", "9", "--max-chi", "900",
                       "--total-chi", "9000", "--seconds", "600", "--out", token,
                       "--password-file", wallet.path / "pw")  # fmt: skip
    assert grant["sender"] == NEW
    wallet.chain.nonces[NEW] = 1
    plan = read_proposal(wallet.prepare(amount="2"))
    authority = asyncio.run(signing_state(lambda: wallet.chain, plan))["authority"]
    proof = authorize(
        wallet.store,
        "daily",
        token.read_text().strip(),
        plan,
        lambda name: signer_of(wallet.store, name, PASSWORD, plan),
        authority,
    )
    assert verify_approval(plan, proof).tx_hash == proof.tx_hash


def test_a_new_account_signs_no_messages(wallet):
    wallet.restore()
    text = wallet.path / "message"
    text.write_text("hello")
    args = ("message", "sign", text, "--account", "me", "--yes", "--out", wallet.path / "x")
    refused = wallet.run(*args, "--password-file", wallet.path / "pw", code=2)
    assert refused["code"] == "message_unavailable"


# --- every other way to sign -----------------------------------------------------------


def test_the_signer_service_serves_grants_and_telegram(wallet):
    wallet.restore()
    token = wallet.path / "grant"
    wallet.run("grant", "create", "daily", "--account", "me", "--recipient", BOB, "--tx-limit",
               "5", "--total-limit", "9", "--max-chi", "900", "--total-chi", "9000", "--seconds",
               "600", "--out", token, "--password-file", wallet.path / "pw")  # fmt: skip
    granted, asked = read_proposal(wallet.prepare()), read_proposal(wallet.prepare(amount="2"))
    asked = asked.model_copy(update={"nonce": 1})
    enqueue(wallet.store, asked)

    class Bot:
        async def ask(self, _plan, _facts):
            return True

    async def serve():
        application = agent_cli.agent_app(wallet.store, "t" * 32, PASSWORD, lambda: wallet.chain)
        agent_cli.attach_telegram(
            application, wallet.store, Bot(), "me", PASSWORD, lambda: wallet.chain
        )
        async with asyncio.timeout(20), TestClient(TestServer(application)) as client:
            headers = {"Authorization": "Bearer " + token.read_text().strip()}
            reply = await client.post("/grants/daily", json=granted.model_dump(), headers=headers)
            proof = Approval.model_validate((await reply.json())["approval"])
            while (request := inbox_entry(wallet, asked)).status == "awaiting_approval":
                await asyncio.sleep(0.02)
            return proof, request.approval

    for plan, proof in zip((granted, asked), asyncio.run(serve()), strict=True):
        assert proof.record is not None
        assert verify_approval(plan, proof).tx_hash == proof.tx_hash


def inbox_entry(wallet, plan):
    return wallet.store.read("request", plan.proposal_id, Request)


def test_the_full_screen_wallet_shows_and_signs_for_a_new_account(wallet):
    wallet.restore()
    wallet.chain.balances[NEW] = 7
    plan = read_proposal(wallet.prepare())
    enqueue(wallet.store, plan)

    async def verify():
        app = WalletApp(wallet.store, lambda: wallet.chain)
        async with app.run_test(size=(100, 60)) as pilot:
            app.query_one("#accounts").focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert NEW in app.query_one("#account-detail").render().plain
            assert OLD not in app.query_one("#account-detail").render().plain
            app.query_one(TabbedContent).active = "inbox-tab"
            await pilot.pause()
            app.query_one("#inbox").focus()
            app.sync_views()  # The two-second timer can tick before Enter.
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            app.screen.query_one(Input).value = PASSWORD
            await pilot.click("#approve")
            await app.workers.wait_for_complete()

    asyncio.run(verify())
    request = inbox_entry(wallet, plan)
    assert request.status == "approved" and request.approval.record is not None


def test_inbox_tracks_the_selected_request_across_updates(wallet, monkeypatch):
    wallet.restore()
    plans = [read_proposal(wallet.prepare(amount=amount)) for amount in ("1", "2")]
    first, second = sorted(plans, key=lambda plan: plan.proposal_id)

    async def verify():
        app = WalletApp(wallet.store, lambda: wallet.chain)
        notices = []
        monkeypatch.setattr(app, "notify", notices.append)
        async with app.run_test(size=(100, 60)):
            inbox = app.query_one("#inbox")
            enqueue(wallet.store, second)
            app.sync_views()
            assert inbox.highlighted_option.id == second.proposal_id

            enqueue(wallet.store, first)
            app.sync_views()
            assert inbox.option_count == 2
            assert inbox.highlighted_option.id == second.proposal_id

            decide(wallet.store, first.proposal_id, None)
            app.sync_views()
            assert "declined" in inbox.get_option_at_index(0).prompt.plain
            assert inbox.highlighted_option.id == second.proposal_id

            wallet.store.remove("request", second.proposal_id)
            app.sync_views()
            assert inbox.option_count == 1
            assert inbox.highlighted_option is None
            assert not notices  # Refreshing the list must not announce a signature.

    asyncio.run(verify())


def test_a_site_gets_the_address_of_its_network(wallet, monkeypatch):
    wallet.restore()
    wallet.run("network", "add", "main", "http://127.0.0.1:1", "--chain-id", "strict-test",
               "--first-block-hash", "A" * 64)  # fmt: skip
    (wallet.store.home / "walletconnect/node_modules").mkdir(parents=True, mode=0o700)
    (wallet.path / "uri").write_text("wc:pairing")
    (wallet.path / "uri").chmod(0o600)
    started = []
    monkeypatch.setenv("XIAN_WALLETCONNECT_PROJECT_ID", "project")
    monkeypatch.setattr(cli, "require_terminal", lambda _output: None)
    monkeypatch.setattr("xian_wallet_cli.chain.Rpc", lambda *_args, **_options: wallet.chain)
    monkeypatch.setattr("xian_wallet_cli.walletconnect_cli.shutil.which", lambda name: name)
    monkeypatch.setattr(
        "xian_wallet_cli.walletconnect_cli.subprocess.run",
        lambda args, **_options: started.append(args) or SimpleNamespace(returncode=0),
    )

    def pair():
        return wallet.invoke("walletconnect", "pair", "--account", "me", "--network", "main",
                             "--uri-file", wallet.path / "uri")  # fmt: skip

    wallet.run("walletconnect", "setup")
    started.clear()
    directory = wallet.store.home / "walletconnect"
    for filename in ("policy.mjs", "bridge.mjs", "package.json", "package-lock.json"):
        path = directory / filename
        original = path.read_bytes()
        path.write_text("earlier release")
        result = pair()
        assert result.exit_code == 2 and "walletconnect setup" in " ".join(result.output.split()), (
            result.output
        )
        assert started == []
        path.write_bytes(original)

    (directory / "policy.mjs").unlink()
    assert pair().exit_code == 2
    assert started == []
    wallet.run("walletconnect", "setup")
    started.clear()
    result = pair()
    assert result.exit_code == 0, result.output
    assert started[0][-3:-1] == ["me", NEW]


def test_everything_can_be_sent_without_working_out_the_fee(wallet, monkeypatch):
    async def estimate(call):
        # The network sets the fee aside before the transfer.
        amount = ContractingDecimal(call["kwargs"]["amount"]["__fixed__"])
        if (
            call["contract"] == "currency"
            and amount + ContractingDecimal("0.6") > wallet.chain.balances[NEW]
        ):
            raise WalletError("simulation_failed", "Not enough coins to send.")
        return 300

    monkeypatch.setattr(wallet.chain, "estimate", estimate)
    wallet.restore()
    wallet.chain.balances[NEW] = ContractingDecimal("70.123456789")
    plan = json.loads(wallet.prepare(amount="max").read_text())
    # 302 chi are supplied, and a longer amount can cost one more.
    assert (plan["amount"], plan["chi_limit"]) == ("69.51745678", 302)
    # Even half a XIAN plus the fee would be too much. A smaller transfer fits.
    wallet.chain.balances[NEW] = ContractingDecimal("1")
    plan = json.loads(wallet.prepare(amount="max").read_text())
    assert (plan["amount"], plan["chi_limit"]) == ("0.394", 302)
    wallet.chain.balances[NEW] = ContractingDecimal("0.60600001")
    assert json.loads(wallet.prepare(amount="max").read_text())["amount"] == "0.00000001"
    wallet.chain.balances[NEW] = ContractingDecimal("70.123456789")
    token = wallet.path / "token.plan"
    wallet.run("send", "--from", "me", "--to", BOB, "--token", "con_token", "--amount", "max",
               "--out", token)  # fmt: skip
    assert json.loads(token.read_text())["kwargs"]["amount"] == {"__fixed__": "70.123456789"}


def test_max_checks_that_the_balance_and_fee_came_from_this_network(wallet):
    wallet.chain.balances[NEW] = ContractingDecimal("1")

    async def estimate(_call):
        wallet.chain.name = "restarted"
        return 300

    wallet.chain.estimate = estimate
    assert wallet.prepare(sender=NEW, amount="max", code=2)["code"] == "network_mismatch"
    assert not list(wallet.path.glob("*.plan"))


@pytest.mark.parametrize("held", ["0", "0.5", "0.606"])
def test_nothing_is_left_to_send(wallet, held):
    wallet.restore()
    wallet.chain.balances[NEW] = ContractingDecimal(held)
    refused = wallet.prepare(amount="max", code=2)
    assert refused["code"] == "not_enough_xian" and "0.606 XIAN" in refused["message"]


def test_a_machine_that_is_never_connected_shows_and_uses_its_address(wallet):
    wallet.chain.up = False
    wallet.run("network", "add", "main", "http://127.0.0.1:1", "--chain-id", "strict-test",
               "--first-block-hash", "A" * 64, "--strict-accounts")  # fmt: skip
    wallet.run("network", "use", "main")
    wallet.chain.expected = Network(chain_id="strict-test", first_block_hash="A" * 64)
    address = wallet.make("create", "me")["address"]
    assert address is not None
    wallet.chain.up = True
    plan = wallet.prepare(address)
    wallet.chain.up = False
    proof = wallet.approve(plan)
    wallet.chain.up = True
    assert wallet.run("submit", plan, "--approval", proof)["status"] == "completed"


def test_a_node_that_is_not_ready_does_not_hide_a_new_account(wallet, monkeypatch):
    async def not_ready():
        raise WalletError("node_not_ready", "The node has not reported a synced chain.")

    monkeypatch.setattr(wallet.chain, "identity", not_ready)
    made = wallet.make("create", "me")
    assert made["name"] == "me" and made["address"] and made["note"] == UNCHECKED
    assert wallet.make("search", "me", code=2)["code"] == "node_not_ready"
