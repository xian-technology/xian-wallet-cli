"""Payouts of the treasury: the arguments only carry a number, so every review reads the rest."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import OldNetwork
from textual.widgets import OptionList, Static
from typer.testing import CliRunner
from xian_py.exception import XianException
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import agent_cli, cli
from xian_wallet_cli.dashboard import WalletApp
from xian_wallet_cli.domain import CallPlan, Network, WalletError
from xian_wallet_cli.permissions import Grant, Request, enqueue, transfer_amount
from xian_wallet_cli.presentation import ReviewApp, preview_data
from xian_wallet_cli.review_facts import needs_person, read_facts
from xian_wallet_cli.state import Store
from xian_wallet_cli.telegram import Telegram, decision_text
from xian_wallet_cli.vault import seal_account

OWNER, TO = Wallet("11" * 32), "ab" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
WAITING = {
    "status": "waiting",
    "contract_name": "currency",
    "amount": ContractingDecimal("2500000.5"),
    "to": TO,
}
PASSWORD = "temporary testing password"
UNREAD = "couldn't read this payout"


def plan(function="pay", contract="dao", proposal_id=7, created_at=None, **fields):
    created_at = created_at or cli.now()
    return CallPlan(
        **{
            "network": NETWORK,
            "sender": OWNER.public_key,
            "nonce": 0,
            "chi_estimate": 100,
            "chi_limit": 100,
            "created_at": created_at,
            "expires_at": created_at + 300,
            "contract": contract,
            "function": function,
            "kwargs": {"proposal_id": proposal_id},
            **fields,
        }
    )


class Node(OldNetwork):
    def __init__(self, record=WAITING, network=NETWORK):
        self.record, self.network, self.asked = record, network, []

    async def identity(self):
        return self.network

    async def state(self, contract, variable, *keys):
        if contract == "_accounts":
            return None
        self.asked.append((contract, variable, *keys))
        if isinstance(self.record, Exception):
            raise self.record
        return self.record


def shown(node, call=None):
    call = call or plan()
    facts = asyncio.run(read_facts(lambda: node, call))
    return preview_data(call, facts)["review"]


def test_the_review_shows_amount_token_and_full_recipient():
    node = Node()
    review = shown(node)
    assert node.asked == [("dao", "payouts", "7")]
    assert (review["title"], review["summary"]) == ("Pay from the treasury", "Payout of proposal 7")
    assert review["fields"]["Amount"] == "2,500,000.5 XIAN"
    assert review["fields"]["Recipient"] == TO
    assert "Warning" not in review["fields"]
    assert "not your account" in review["fields"]["What happens"]
    assert list(review["fields"])[:2] == ["Amount", "Recipient"]
    cancel = shown(Node(), plan("cancel_payout"))
    assert cancel["title"] == "Cancel a treasury payout"
    assert "can't take it back" in cancel["fields"]["What happens"]


@pytest.mark.parametrize(
    "amount, text",
    [
        (12345678901234567890, "12,345,678,901,234,567,890"),
        (ContractingDecimal("0.000000001"), "0.000000001"),
        (ContractingDecimal("1000000"), "1,000,000"),
        ({"__fixed__": "40"}, "40"),
    ],
)
def test_the_amount_keeps_every_digit(amount, text):
    assert shown(Node({**WAITING, "amount": amount}))["fields"]["Amount"] == f"{text} XIAN"


@pytest.mark.parametrize("contract", ["con_xian", "XIAN", "currency "])
def test_only_the_contract_says_what_xian_is(contract):
    fields = shown(Node({**WAITING, "contract_name": contract}))["fields"]
    assert fields["Amount"] == f"2,500,000.5 of the token {contract}"


@pytest.mark.parametrize("status", ["paid", "cancelled"])
def test_says_that_nothing_is_left_to_do(status):
    fields = shown(Node({**WAITING, "status": status}))["fields"]
    assert fields["Warning"] == f"This payout was already {status}, so this call changes nothing."
    assert fields["Recipient"] == TO


@pytest.mark.parametrize(
    "node",
    [
        Node(record)
        for record in (
            None,
            "text",
            {},
            {**WAITING, "amount": "much"},
            {**WAITING, "amount": None},
            {**WAITING, "to": 5},
            {**WAITING, "contract_name": ""},
            {**WAITING, "status": "?"},
            XianException("down"),
            OSError("down"),
            WalletError("rpc", "down"),
        )
    ]
    # Another network can have a payout with the same number.
    + [Node(network=Network(chain_id="wallet-test", first_block_hash="B" * 64))],
)
def test_says_clearly_when_it_could_not_be_read(node):
    review = shown(node)
    assert UNREAD in review["fields"]["Warning"]
    assert "Amount" not in review["fields"] and "Recipient" not in review["fields"]
    assert review["summary"] == "Payout of proposal 7"


@pytest.mark.parametrize("number", ["7:x", -1, True, None, {"__fixed__": "7.5"}])
def test_reads_nothing_for_a_strange_number(number):
    node = Node()
    review = shown(node, plan(proposal_id=number))
    assert review["summary"] == "Payout without a valid number"
    assert UNREAD in review["fields"]["Warning"] and node.asked == []


def test_a_review_that_was_given_no_facts_says_so_too():
    assert UNREAD in preview_data(plan())["review"]["fields"]["Warning"]
    assert UNREAD in decision_text(plan())


@pytest.mark.parametrize(
    "call", [plan(contract="con_dao"), plan("get_payout"), plan("transfer", "currency")]
)
def test_every_other_call_stays_as_it_is(call):
    node = Node()
    assert "What happens" not in shown(node, call)["fields"]
    assert not needs_person(call) and ("dao", "payouts", "7") not in node.asked


# Every way to approve


@pytest.fixture(scope="module")
def signer():
    return seal_account("me", "private_key", OWNER.private_key, PASSWORD)


@pytest.fixture
def wallet(tmp_path, monkeypatch, signer):
    node = Node()
    monkeypatch.setattr(cli, "Rpc", lambda url: node)
    store = Store(tmp_path / "wallet")
    store.add("account", "me", signer)
    draft = tmp_path / "proposal.json"
    draft.write_text(plan().model_dump_json())

    def run(*args, code=0, **options):
        result = CliRunner().invoke(cli.app, ["--home", str(store.home), *args], **options)
        assert result.exit_code == code, result.output
        return result.output

    return SimpleNamespace(node=node, store=store, draft=draft, run=run, path=tmp_path)


def test_approving_in_the_terminal_shows_the_payout(wallet, monkeypatch):
    monkeypatch.setattr(cli, "require_terminal", lambda _output: None)
    key = wallet.path / "key"
    key.write_text("11" * 32)
    key.chmod(0o600)
    args = ("approve", str(wallet.draft), "--key-file", str(key), "--out")
    out = wallet.path / "approval.json"
    text = wallet.run(*args, str(out), input="n\n", code=2)
    assert "2,500,000.5 XIAN" in text and TO in text.replace("\n", "")
    wallet.run(*args, str(out), input="y\n")
    assert out.exists()


def test_yes_never_approves_a_payout(wallet):
    out = wallet.path / "approval.json"
    text = wallet.run(
        "--json", "approve", str(wallet.draft), "--key-file", "none", "--yes", "--out", str(out),
        code=2,
    )  # fmt: skip
    assert json.loads(text)["error"]["code"] == "person_required" and not out.exists()


def test_the_full_screen_review_shows_the_payout(wallet, monkeypatch):
    seen = []

    class Review(ReviewApp):
        def run(self):
            async def draw():
                async with self.run_test(size=(100, 60)):
                    seen.append("\n".join(item.render().plain for item in self.query(Static)))

            asyncio.run(draw())
            return False

    monkeypatch.setattr(cli, "ReviewApp", Review)
    monkeypatch.setattr(agent_cli, "ReviewApp", Review)
    monkeypatch.setattr(cli, "require_terminal", lambda _output: None)
    wallet.run("approve", str(wallet.draft), "--textual", "--out", "none", code=2)
    wallet.run("ui", "--proposal", str(wallet.draft))
    item = enqueue(wallet.store, plan())
    wallet.run("inbox", "review", item.proposal.proposal_id, "--account", "me", code=2)
    assert [("2,500,000.5 XIAN" in text, TO in text) for text in seen] == [(True, True)] * 3


def test_the_inbox_of_the_full_screen_wallet_shows_the_payout(wallet):
    enqueue(wallet.store, plan())

    async def verify():
        app = WalletApp(wallet.store, lambda: wallet.node)
        async with app.run_test(size=(100, 60)) as pilot:
            app.query_one("TabbedContent").active = "inbox-tab"
            await pilot.pause()
            inbox = app.query_one("#inbox", OptionList)
            inbox.focus()
            inbox.highlighted = 0
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return "\n".join(item.render().plain for item in app.screen.query(Static))

    text = asyncio.run(verify())
    assert "2,500,000.5 XIAN" in text and TO in text


def test_telegram_shows_the_payout(wallet, monkeypatch):
    sent = []

    async def call(_self, _session, method, parameters):
        sent.append(parameters)
        return {"message_id": 1}

    async def poll(*_args):
        return False

    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setattr(Telegram, "poll", poll)
    token = wallet.path / "bot"
    token.write_text("1:" + "a" * 30)
    token.chmod(0o600)
    item = enqueue(wallet.store, plan())
    wallet.run(
        "inbox", "telegram", item.proposal.proposal_id, "--account", "me",
        "--token-file", str(token), "--owner-id", "5",
    )  # fmt: skip
    assert f"Recipient: {TO}" in sent[0]["text"] and "2,500,000.5 XIAN" in sent[0]["text"]
    assert wallet.store.read("request", item.proposal.proposal_id, Request).status == "declined"


def test_preparing_shows_the_payout_at_once(wallet):
    async def number(*_args):
        return 100

    wallet.node.nonce = wallet.node.estimate = number
    args = wallet.path / "args.json"
    args.write_text('{"proposal_id": 7}')
    text = wallet.run(
        "--json", "prepare-call", "--from", "me", "--contract", "dao", "--function", "pay",
        "--args", str(args), "--out", str(wallet.path / "new.json"),
    )  # fmt: skip
    assert json.loads(text)["data"]["review"]["fields"]["Recipient"] == TO


def test_the_telegram_bridge_of_the_signer_shows_the_payout(wallet):
    asked = []

    class Bot:
        async def ask(self, plan, facts):
            asked.append(decision_text(plan, facts))
            return False

    item = enqueue(wallet.store, plan())

    async def verify():
        application = agent_cli.agent_app(wallet.store, "t" * 32, PASSWORD, lambda: wallet.node)
        agent_cli.attach_telegram(
            application, wallet.store, Bot(), "me", PASSWORD, lambda: wallet.node
        )
        async with asyncio.timeout(5):
            lifecycle = application.cleanup_ctx[-1](application)
            await anext(lifecycle)
            read = (wallet.store.read, "request", item.proposal.proposal_id, Request)
            while read[0](*read[1:]).status == "awaiting_approval":
                await asyncio.sleep(0.01)
            await anext(lifecycle, None)

    asyncio.run(verify())
    assert len(asked) == 1 and f"Recipient: {TO}" in asked[0]


@pytest.mark.parametrize("function", ["pay", "cancel_payout"])
def test_no_grant_covers_a_payout(function):
    grant = Grant(
        name="daily", account="me", sender=OWNER.public_key, network=NETWORK, recipient=TO,
        contract="dao", tx_limit="1", total_limit="1", max_chi=1_000, total_chi=1_000,
        expires_at=cli.now() + 60, token_hash="C" * 64,
    )  # fmt: skip
    for kwargs in ({"proposal_id": 7}, {"to": TO, "amount": 1}):
        with pytest.raises(WalletError, match="outside the permitted"):
            transfer_amount(grant, plan(function, kwargs=kwargs))
