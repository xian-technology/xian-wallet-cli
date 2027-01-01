"""Registered names: paying by name, and getting, renewing and choosing one."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import OldNetwork, paid_policy
from textual.widgets import OptionList, Static
from typer.testing import CliRunner
from xian_py.exception import XianException
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import cli
from xian_wallet_cli.activity import Activity
from xian_wallet_cli.chain import Finality
from xian_wallet_cli.dashboard import WalletApp
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.registry import xian_name
from xian_wallet_cli.state import Store
from xian_wallet_cli.vault import Account, AccountBackup

ME, BOB, EVE = Wallet("11" * 32).public_key, "ab" * 32, "cd" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
REGISTRY = "con_nameservice"
SOON, LATER = timedelta(days=20), timedelta(days=200)


def chain_time(delta):
    return str((datetime.now(UTC) + delta).replace(tzinfo=None, second=30))


class Node(OldNetwork):
    def __init__(self):
        self.client = self
        self.owners = {"bob": BOB, "bobby": BOB, "mine": ME, "older": ME, "shop": "con_shop"}
        self.expiries = {"mine": chain_time(LATER), "older": chain_time(SOON)}
        self.primary = {BOB: "bobby", ME: "mine"}
        self.terms = {"enabled": True, "mint_price": 12, "registration_period": 365}
        self.terms["forever_price"], self.permanent = 60, set()
        self.balance, self.approved = ContractingDecimal("100"), None
        self.known, self.index, self.down = True, True, False
        self.received, self.rows, self.nonces = ["older", "gone"], {}, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def identity(self):
        return NETWORK

    async def nonce(self, _sender):
        return self.nonces

    async def estimate(self, _call):
        return 1_000

    async def lookup(self, tx_hash):
        return self.rows.get(tx_hash)

    async def functions(self, contract):
        found = {REGISTRY: {"resolve", "primary_name"}, "currency": {"transfer"}}
        return found.get(contract, set()) if self.known or contract != REGISTRY else set()

    async def call(self, contract, function, kwargs, **_options):
        assert contract == REGISTRY
        if self.down or not self.known:
            raise XianException("Simulation failed.")
        if function == "primary_name":
            return self.primary.get(kwargs["address"])
        if function == "expiry_of":
            return self.expiries.get(kwargs["name"])
        assert function == "resolve"
        return self.owners.get(kwargs["name"])

    async def state(self, contract, variable, *keys):
        return await self.get_state(contract, variable, *keys)

    async def get_fee_policy(self):
        return paid_policy(20)

    async def get_state(self, contract, variable, *keys):
        if contract == "_accounts":
            return None
        if contract == REGISTRY and variable == "permanent":
            return True if keys[0] in self.permanent else None
        if contract == REGISTRY:
            return self.terms.get(variable) if self.known else None
        if (contract, variable) == ("currency", "approvals"):
            assert keys[1] == REGISTRY
            return self.approved
        return {"balances": self.balance}[variable]

    async def event_page(self, contract, event, *, filters, limit, after_id):
        assert contract == REGISTRY
        if self.index is not True and self.index != event:
            raise XianException("no index")
        names = {"NameRegistered": ["mine"], "NameTransferred": self.received}[event]
        assert set(filters) == {{"NameRegistered": "owner", "NameTransferred": "to"}[event]}
        items = [SimpleNamespace(data_indexed={"name": name}, data={}) for name in names]
        return SimpleNamespace(items=items, full=False, scanned_id=1)


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    node, count = Node(), iter(range(100))
    monkeypatch.setattr(cli, "Rpc", lambda _url: node)
    store = Store(tmp_path / "home")
    account = Account(name="me", address=ME, kind="watch")
    store.add("account", "me", AccountBackup(account=account))

    def text(*args, code=0):
        result = CliRunner().invoke(cli.app, ["--home", str(store.home), *args])
        assert result.exit_code == code, result.output
        return result.output

    def run(*args, code=0):
        answer = json.loads(text("--json", *args, code=code))
        return answer["error"] if code else answer["data"]

    def prepare(*args, code=0):
        out = tmp_path / f"{next(count)}.plan"
        answer = run(*args, "--out", str(out), code=code)
        assert out.exists() is (code == 0)
        return answer if code else (answer, json.loads(out.read_text()))

    return SimpleNamespace(node=node, store=store, run=run, text=text, prepare=prepare,
                           path=tmp_path)  # fmt: skip


@pytest.mark.parametrize(
    "text, name",
    [("Bob", "bob"), (" b0b ", "b0b"), ("a" * 32, "a" * 32), ("ab", None), ("a" * 33, None),
     ("a_b", None), ("b\u043eb", None), ("\u212aab", None), ("a b", None), ("", None)],
)  # fmt: skip
def test_only_plain_letters_and_digits_are_a_name(text, name):
    assert xian_name(text) == name


# Paying by name

PAY = ("prepare", "--from", "me", "--amount", "5", "--to")


def test_paying_a_name_binds_the_full_address(wallet):
    data, plan = wallet.prepare(*PAY, "@Bob")
    assert plan["recipient"] == BOB
    fields = data["review"]["fields"]
    assert fields["To"] == BOB
    # The name the account shows itself with, read from the node of whoever looks at it.
    assert fields["Registered name"] == "bobby"
    wallet.node.owners["bob"] = EVE
    assert wallet.prepare(*PAY, "@bob")[1]["recipient"] == EVE


@pytest.mark.parametrize(
    "command",
    [
        (*PAY, "@bob"),
        (*PAY, "@bob", "--token", "con_gold"),
        ("nft", "transfer", "con_art", "7", "--from", "me", "--to", "@bob"),
    ],
)
def test_a_name_must_belong_to_the_network_of_the_proposal(wallet, command):
    resolve = wallet.node.call
    estimates = []

    async def estimate(payload):
        estimates.append(payload)
        return 1_000

    async def restarted():
        return Network(chain_id=NETWORK.chain_id, first_block_hash="B" * 64)

    async def call(contract, function, kwargs, **options):
        answer = await resolve(contract, function, kwargs, **options)
        if function == "resolve":
            wallet.node.identity = restarted
        return answer

    wallet.node.call = call
    wallet.node.estimate = estimate
    assert wallet.prepare(*command, code=2)["code"] == "network_mismatch"
    assert not estimates


def test_says_which_account_the_name_stands_for(wallet):
    out = str(wallet.path / "x")
    shown = wallet.text(*PAY, "@bob", "--out", out).replace("\n", "").replace(" ", "")
    assert f"bobstandsfor{BOB}" in shown


def test_every_command_with_a_recipient_takes_a_name(wallet):
    token = ("send", "--from", "me", "--amount", "5", "--token", "con_gold", "--to", "@bob")
    assert wallet.prepare(*token)[1]["kwargs"]["to"] == BOB
    nft = ("nft", "transfer", "con_art", "7", "--from", "me", "--to", "@bob")
    data, plan = wallet.prepare(*nft)
    assert plan["kwargs"]["to"] == BOB
    assert data["review"]["fields"]["Registered name"] == "bobby"
    assert wallet.run("contact", "add", "friend", "@bob")["address"] == BOB


@pytest.mark.parametrize(
    "text, code",
    [("@nobody", "name_not_found"), ("@a_b", "invalid_name"), ("@", "invalid_name"),
     ("@shop", "name_without_account"), ("bob", "record_not_found")],
)  # fmt: skip
def test_never_guesses_a_recipient(wallet, text, code):
    error = wallet.prepare(*PAY, text, code=2)
    assert error["code"] == code
    if text == "bob":
        # A mistyped contact must not pay a stranger who has registered that word.
        assert "@bob" in error["message"]


def test_an_answer_that_did_not_come_is_not_a_free_name(wallet):
    wallet.node.down = True
    assert wallet.prepare(*PAY, "@bob", code=2)["code"] == "rpc_error"
    wallet.node.down, wallet.node.known = False, False
    assert wallet.prepare(*PAY, "@bob", code=2)["code"] == "name_not_found"


def test_a_missing_name_never_holds_a_payment_up(wallet, monkeypatch):
    del wallet.node.primary[BOB]
    assert "Registered name" not in wallet.prepare(*PAY, BOB)[0]["review"]["fields"]
    wallet.node.down = True
    assert "Registered name" not in wallet.prepare(*PAY, BOB)[0]["review"]["fields"]

    waited = []

    async def slow(*_args, **_options):
        await asyncio.sleep(0.5)
        waited.append(True)

    monkeypatch.setattr("xian_wallet_cli.review_facts.NAME_SECONDS", 0.01)
    wallet.node.call = slow
    wallet.prepare(*PAY, BOB)
    assert not waited


# Own names


def test_shows_the_names_of_an_account(wallet):
    data = wallet.run("names", "show", "me")
    assert [(item["name"], item["primary"], item["expires_soon"]) for item in data["names"]] == [
        ("mine", True, False),
        ("older", False, True),
    ]
    assert data["names"][0]["expires"][:16] == wallet.node.expiries["mine"][:16].replace(" ", "T")
    assert data["complete"] is True
    shown = wallet.text("names", "show", "me")
    assert "mine  your primary name" in shown and "expires soon" in shown


def test_without_an_index_it_shows_what_this_wallet_knows(wallet):
    wallet.node.index = False
    data = wallet.run("names", "show", "me")
    assert [item["name"] for item in data["names"]] == ["mine"] and data["complete"] is False
    assert "names may be missing" in wallet.text("names", "show", "me")
    # Either answer missing makes the list incomplete.
    wallet.node.index = "NameTransferred"
    assert wallet.run("names", "show", "me")["complete"] is False
    wallet.node.index = False
    # Looking up an own name adds it.
    wallet.run("names", "find", "older", "--from", "me")
    assert len(wallet.run("names", "show", "me")["names"]) == 2
    # Another account of this wallet does not get it.
    assert wallet.run("names", "show", BOB)["names"][0]["name"] == "bobby"
    wallet.node.owners["older"] = EVE
    assert len(wallet.run("names", "show", "me")["names"]) == 1


def test_a_name_that_starts_with_the_next_block(wallet):
    del wallet.node.expiries["mine"]
    assert wallet.run("names", "show", "me")["names"][0]["expires"] is None
    assert "starts with the next block" in wallet.text("names", "show", "me")
    for step in ("renew", "use"):
        error = wallet.prepare("names", step, "mine", "--from", "me", code=2)
        assert error["code"] == "name_starts_soon"


@pytest.mark.parametrize(
    "text, standing, address",
    [("free1", "free", None), ("Bob", "taken", BOB), ("mine", "own", ME),
     ("currency", "contract", None), ("a_b", "invalid", None)],
)  # fmt: skip
def test_finds_out_what_a_name_is(wallet, text, standing, address):
    data = wallet.run("names", "find", text, "--from", "me")
    assert (data["standing"], data["account"]) == (standing, address)
    assert (data["price"], data["days"], data["open"]) == ("12", 365, True)
    assert data["forever_price"] == "60"


def test_a_network_without_a_registry(wallet):
    wallet.node.known = False
    for args in (("find", "bob"), ("show", "me")):
        assert wallet.run("names", *args, code=2)["code"] == "no_names"
    assert wallet.prepare("names", "register", "free1", "--from", "me", code=2)["code"] == (
        "no_names"
    )


# Registering, renewing and choosing


@pytest.mark.parametrize(
    "step, name, function", [("register", "free1", "mint_name"), ("renew", "mine", "renew_name")]
)
def test_paying_for_a_name_takes_exactly_the_price_in_two_steps(wallet, step, name, function):
    args = ("names", step, name.upper(), "--from", "me")
    data, plan = wallet.prepare(*args)
    assert (data["operation"], data["price"], data["days"]) == ("allow", "12", 365)
    assert "same command" in data["next"]
    assert (plan["contract"], plan["function"]) == ("currency", "approve")
    assert plan["kwargs"] == {"amount": {"__fixed__": "12"}, "to": REGISTRY}
    wallet.node.approved = ContractingDecimal("12")
    data, plan = wallet.prepare(*args)
    assert data["operation"] == step and data["name"] == name
    assert (plan["contract"], plan["function"], plan["kwargs"]) == (
        REGISTRY, function, {"name": name},
    )  # fmt: skip
    assert data["review"]["title"] == f"{step.title()} a name"
    # Whoever approves it sees the price of their own node.
    fields = data["review"]["fields"]
    assert fields["Price"] == "12 XIAN for 365 days"
    # The price has risen: the allowance no longer covers it.
    wallet.node.terms["mint_price"] = 13
    assert wallet.prepare(*args)[1]["kwargs"]["amount"] == {"__fixed__": "13"}


@pytest.mark.parametrize(
    "step, name, function, title",
    [("register", "free1", "mint_name", "Register a name"),
     ("renew", "mine", "renew_name", "Keep a name forever")],
)  # fmt: skip
def test_a_name_can_be_bought_forever(wallet, step, name, function, title):
    args = ("names", step, name, "--from", "me", "--forever")
    wallet.node.balance = ContractingDecimal("200")
    # An allowance for one period is not enough.
    wallet.node.approved = ContractingDecimal("12")
    data, plan = wallet.prepare(*args)
    assert (data["operation"], data["price"], data["days"]) == ("allow", "60", None)
    assert plan["kwargs"] == {"amount": {"__fixed__": "60"}, "to": REGISTRY}
    wallet.node.approved = ContractingDecimal("60")
    data, plan = wallet.prepare(*args)
    assert (plan["function"], plan["kwargs"]) == (function, {"name": name, "forever": True})
    assert data["review"]["title"] == title
    assert data["review"]["fields"]["Price"] == "60 XIAN forever"


def test_a_name_that_is_yours_forever_has_nothing_to_renew(wallet):
    wallet.node.permanent, wallet.node.expiries = {"older"}, {}
    names = wallet.run("names", "show", "me")["names"]
    assert [(item["expires"], item["expires_soon"]) for item in names] == [
        (None, False),
        ("forever", False),
    ]
    assert "older  yours forever" in wallet.text("names", "show", "me")
    for choice in ((), ("--forever",)):
        error = wallet.prepare("names", "renew", "older", "--from", "me", *choice, code=2)
        assert error["code"] == "yours_forever"
    wallet.prepare("names", "use", "older", "--from", "me")


def test_a_network_that_sells_names_for_a_period_only(wallet):
    del wallet.node.terms["forever_price"]
    assert wallet.run("names", "find", "free1")["forever_price"] is None
    args = ("names", "register", "free1", "--from", "me")
    assert wallet.prepare(*args, "--forever", code=2)["code"] == "not_sold_forever"
    wallet.prepare(*args)


def test_choosing_the_name_to_be_shown_with(wallet):
    data, plan = wallet.prepare("names", "use", "older", "--from", "me")
    assert data["operation"] == "use" and "price" not in data
    assert (plan["function"], plan["kwargs"]) == ("set_primary_name", {"name": "older"})
    assert not {"Price", "Warning"} & set(data["review"]["fields"])
    error = wallet.prepare("names", "use", "mine", "--from", "me", code=2)
    assert error["code"] == "already_primary"


@pytest.mark.parametrize(
    "step, name, code",
    [("register", "bob", "name_taken"), ("register", "mine", "name_is_yours"),
     ("register", "currency", "name_of_a_contract"), ("register", "a_b", "invalid_name"),
     ("renew", "bob", "not_your_name"), ("renew", "free1", "not_your_name"),
     ("use", "bob", "not_your_name")],
)  # fmt: skip
def test_refuses_before_a_fee_is_paid(wallet, step, name, code):
    assert wallet.prepare("names", step, name, "--from", "me", code=2)["code"] == code


def test_remembers_a_name_that_is_being_registered(wallet):
    wallet.node.index = False
    wallet.prepare("names", "register", "free1", "--from", "me")
    assert len(wallet.run("names", "show", "me")["names"]) == 1
    wallet.node.owners["free1"] = ME
    assert [item["name"] for item in wallet.run("names", "show", "me")["names"]] == [
        "free1",
        "mine",
    ]


def test_stops_when_the_network_changes_in_between(wallet):
    seen = iter([NETWORK, Network(chain_id="wallet-test", first_block_hash="B" * 64)])

    async def identity():
        return next(seen)

    wallet.node.identity = identity
    error = wallet.prepare("names", "use", "older", "--from", "me", code=2)
    assert error["code"] == "network_mismatch"


def test_closed_registration_still_renews(wallet):
    wallet.node.terms["enabled"] = False
    args = ("--from", "me")
    assert wallet.prepare("names", "register", "free1", *args, code=2)["code"] == "names_closed"
    wallet.prepare("names", "renew", "mine", *args)


def test_the_balance_has_to_cover_price_and_fee(wallet):
    wallet.node.balance = ContractingDecimal("12.01")
    args = ("names", "register", "free1", "--from", "me")
    error = wallet.prepare(*args, code=2)
    assert error["code"] == "not_enough_xian" and "12.01" in error["message"]

    async def refused(_call):
        raise WalletError("simulation_failed", "Transfer amount exceeds balance!")

    estimate, wallet.node.estimate = wallet.node.estimate, refused
    wallet.node.balance = ContractingDecimal("11")
    assert wallet.prepare(*args, code=2)["code"] == "not_enough_xian"
    wallet.node.estimate = estimate
    wallet.node.balance = ContractingDecimal("70")
    wallet.prepare(*args)


def test_a_lost_answer_never_pays_for_a_name_twice(wallet):
    args = ("names", "renew", "mine", "--from", "me")
    wallet.node.approved = ContractingDecimal("12")
    _, plan = wallet.prepare(*args)
    from xian_wallet_cli.activity import purpose

    row = Activity(
        network=NETWORK, tx_hash="B" * 64, proposal_id="C" * 64, sender=ME, contract=REGISTRY,
        function="renew_name", timestamp=cli.now(), status="pending", purpose=purpose(plan),
    )  # fmt: skip
    wallet.store.add("activity", f"wallet-test/{'A' * 64}/{'B' * 64}", row)
    # It went through, so the allowance is used up. The next step must not be a new allowance.
    wallet.node.rows["B" * 64] = Finality(tx_hash="B" * 64, status="completed", height=5)
    wallet.node.approved = None
    assert wallet.prepare(*args, code=2)["code"] == "earlier_transaction_completed"
    wallet.prepare("names", "renew", "older", "--from", "me")


def test_the_review_warns_when_the_price_cannot_be_read(wallet):
    wallet.node.approved = ContractingDecimal("12")
    out = wallet.path / "plan"
    wallet.run("names", "register", "free1", "--from", "me", "--out", str(out))
    review = wallet.run("preview", str(out))["review"]
    assert (review["title"], review["summary"]) == ("Register a name", "free1")
    assert "couldn't read the price" in review["fields"]["Warning"]


def test_the_price_of_a_period_is_never_shown_for_forever(wallet):
    from xian_wallet_cli.domain import CallPlan
    from xian_wallet_cli.review_facts import facts_now

    plan = CallPlan(
        network=NETWORK, sender=ME, nonce=0, chi_estimate=1, chi_limit=1, created_at=1,
        expires_at=2, contract=REGISTRY, function="mint_name",
        kwargs={"name": "free1", "forever": True},
    )  # fmt: skip
    assert facts_now(lambda: wallet.node, plan) == {"Price": "60 XIAN forever"}
    del wallet.node.terms["forever_price"]
    assert facts_now(lambda: wallet.node, plan) == {}


def test_the_full_screen_wallet_shows_the_primary_name(wallet, monkeypatch):
    async def nothing(*_args):
        return "0"

    async def balance(_address):
        return "5"

    monkeypatch.setattr("xian_wallet_cli.dashboard.read_free_stake", nothing)
    wallet.node.balance = balance

    async def shown():
        app = WalletApp(wallet.store, lambda: wallet.node)
        async with app.run_test(size=(100, 60)) as pilot:
            accounts = app.query_one("#accounts", OptionList)
            accounts.focus()
            accounts.highlighted = 0
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return app.query_one("#account-detail", Static).render().plain

    assert "@mine" in asyncio.run(shown())
    wallet.node.down = True
    assert "5 XIAN" in asyncio.run(shown())


def test_a_balance_that_just_covers_price_and_fee_is_enough():
    from xian_wallet_cli.names import require_price
    from xian_wallet_cli.staking import Funds

    require_price(Funds("12.5", paid_policy(20)), "12", 10)
    with pytest.raises(WalletError):
        require_price(Funds("12.5", paid_policy(20)), "12", 11)


def test_an_account_that_allowed_nothing_has_no_allowance(wallet):
    from xian_wallet_cli.registry import read_offer

    assert asyncio.run(read_offer(wallet.node, ME)).approved == "0"


@pytest.mark.parametrize("function, asked", [("renew_name", 1), ("set_primary_name", 0), ("x", 0)])
def test_only_steps_that_pay_ask_for_the_price(function, asked):
    from xian_wallet_cli.domain import CallPlan
    from xian_wallet_cli.review_facts import fact_readers

    plan = CallPlan(
        network=NETWORK, sender=ME, nonce=0, chi_estimate=1, chi_limit=1, created_at=1,
        expires_at=2, contract=REGISTRY, function=function, kwargs={"name": "mine"},
    )  # fmt: skip
    assert len(fact_readers(plan)) == asked
