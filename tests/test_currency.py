"""The balance in dollars, euros and other currencies, by the DEX of the network."""

import asyncio
import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from conftest import OldNetwork
from textual.widgets import OptionList, Static
from typer.testing import CliRunner

from xian_wallet_cli import cli, fiat
from xian_wallet_cli.dashboard import WalletApp
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.profiles import NetworkProfile
from xian_wallet_cli.state import Store
from xian_wallet_cli.vault import Account, AccountBackup

ME = "ab" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
POOL = {
    ("toks_to_pair", "con_usd", "currency"): 7,
    ("pairs", "7", "reserve0"): Decimal("500"),
    ("pairs", "7", "reserve1"): Decimal("2000"),
}


class Node(OldNetwork):
    pool, asked = POOL, []

    def __init__(self, _url=None, expected=None):
        self.expected = expected

    async def identity(self):
        return NETWORK

    async def balance(self, _address, _contract="currency"):
        return "1234.5"

    async def state(self, contract, variable, *keys):
        if contract == "con_pairs":
            self.asked.append((variable, *keys))
            return self.pool.get((variable, *keys))
        return await super().state(contract, variable, *keys)

    async def has_function(self, _contract, _function):
        return False

    async def call(self, *_args):
        return None


@pytest.fixture
def rates(monkeypatch):
    """The exchange rate service, and what it was asked."""
    service = SimpleNamespace(answer={"rates": {"EUR": 0.5, "JPY": 100}}, status=200, asked=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            service.asked.append(self.path)
            self.send_response(service.status)
            self.end_headers()
            self.wfile.write(json.dumps(service.answer).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(fiat, "RATES_URL", f"http://127.0.0.1:{server.server_port}/latest")
    monkeypatch.setattr(fiat, "_rates", {})
    yield service
    server.shutdown()
    server.server_close()


@pytest.fixture
def wallet(tmp_path, monkeypatch, rates):
    monkeypatch.setattr(cli, "Rpc", Node)
    monkeypatch.setattr(Node, "pool", dict(POOL))
    monkeypatch.setattr(Node, "asked", [])
    home = tmp_path / "home"

    def run(*args, code=0):
        result = CliRunner().invoke(cli.app, ["--home", str(home), "--json", *args])
        assert result.exit_code == code, result.output
        return json.loads(result.stdout)["error" if code else "data"]

    def add(name, *args):
        return run(
            "network", "add", name, "https://node.example", "--chain-id", "wallet-test",
            "--first-block-hash", "A" * 64, *args,
        )  # fmt: skip

    return SimpleNamespace(run=run, add=add, home=home, store=Store(home), rates=rates)


def test_the_balance_comes_with_its_value_only_when_asked(wallet):
    wallet.add("main", "--dollar-token", "con_usd")
    wallet.run("network", "use", "main")
    assert "estimate" not in wallet.run("balance", ME)
    assert (Node.asked, wallet.rates.asked) == ([], [])
    assert wallet.run("balance", ME, "--in", "usd")["estimate"] == "308.63 USD"
    assert wallet.rates.asked == []
    answer = wallet.run("balance", ME, "--in", "EUR")
    assert (answer["amount"], answer["estimate"]) == ("1234.5", "154.31 EUR")
    # The service learns the currency and nothing else, once an hour.
    wallet.run("balance", ME, "--in", "EUR")
    assert wallet.rates.asked == ["/latest?base=USD&symbols=EUR"]
    rate, at = fiat._rates[fiat.Currency.EUR]
    fiat._rates[fiat.Currency.EUR] = rate, at - 3600
    wallet.run("balance", ME, "--in", "EUR")
    assert len(wallet.rates.asked) == 2


def test_the_network_of_one_command_brings_its_own_token(wallet):
    wallet.add("main", "--dollar-token", "con_other")
    wallet.add("second", "--dollar-token", "con_usd")
    wallet.run("network", "use", "main")
    assert wallet.run("--network", "second", "balance", ME, "--in", "USD")["estimate"]
    assert wallet.run("balance", ME, "--in", "USD", code=2)["code"] == "price_unavailable"


def test_a_dollar_token_can_be_set_and_removed_later(wallet):
    wallet.add("main")
    wallet.run("network", "use", "main")
    error = wallet.run("balance", ME, "--in", "EUR", code=2)
    assert error["code"] == "dollar_token_missing"
    assert "network dollar-token main CONTRACT" in error["message"]
    assert wallet.run("network", "dollar-token", "main", "con_usd")["dollar_token"] == "con_usd"
    assert wallet.run("balance", ME, "--in", "EUR")["estimate"] == "154.31 EUR"
    assert wallet.run("network", "dollar-token", "main")["dollar_token"] is None
    assert wallet.run("balance", ME, "--in", "EUR", code=2)["code"] == "dollar_token_missing"
    assert wallet.run("network", "dollar-token", "none", code=2)["code"] == "record_not_found"
    assert wallet.run("network", "dollar-token", "main", "not a name", code=2)


def test_a_node_without_a_profile_needs_one_first(wallet):
    error = wallet.run("balance", ME, "--in", "EUR", code=2)
    assert "network add" in error["message"] and "--dollar-token" in error["message"]


@pytest.mark.parametrize("pool", [{}, {**POOL, ("pairs", "7", "reserve1"): Decimal(0)}])
def test_without_a_pool_there_is_no_price(wallet, pool, monkeypatch):
    monkeypatch.setattr(Node, "pool", pool)
    wallet.add("main", "--dollar-token", "con_usd")
    wallet.run("network", "use", "main")
    error = wallet.run("balance", ME, "--in", "USD", code=2)
    assert error["message"] == "There is no price for XIAN on this network yet."


@pytest.mark.parametrize(
    ("status", "answer"),
    [(503, {"rates": {"EUR": 0.5}}), (200, {"rates": {}}), (200, {"rates": {"EUR": -1}}), (200, 1)],
)
def test_without_a_rate_it_says_so_and_asks_again_next_time(wallet, status, answer):
    wallet.add("main", "--dollar-token", "con_usd")
    wallet.run("network", "use", "main")
    good = wallet.rates.answer
    wallet.rates.status, wallet.rates.answer = status, answer
    error = wallet.run("balance", ME, "--in", "EUR", code=2)
    assert error["message"] == "The EUR exchange rate could not be loaded."
    wallet.rates.status, wallet.rates.answer = 200, good
    assert wallet.run("balance", ME, "--in", "EUR")["estimate"] == "154.31 EUR"


def test_only_xian_has_a_value(wallet):
    wallet.add("main", "--dollar-token", "con_usd")
    for args in (["--token", "con_gold", ME], ["--private-wallet", "x.wallet"]):
        assert wallet.run("balance", *args, "--in", "EUR", code=2)["code"] == "invalid_options"


@pytest.mark.parametrize(
    ("balance", "price", "currency", "text"),
    [
        ("1234.5", "0.25", "EUR", "308.63"),
        ("1234.5", "100", "JPY", "123,450"),
        ("0.01", "0.25", "EUR", "< 0.01"),
        ("0.04", "0.25", "EUR", "0.01"),
        ("0", "0.25", "EUR", "0.00"),
        ("0.001", "0.25", "JPY", "< 1"),
    ],
)
def test_amounts_read_as_in_the_other_wallets(balance, price, currency, text):
    assert fiat.estimate(balance, Decimal(price), fiat.Currency(currency)) == f"{text} {currency}"


def test_the_full_screen_wallet_shows_it_too(wallet):
    account = Account(name="watch-test", address=ME, kind="watch")
    wallet.store.add("account", account.name, AccountBackup(account=account))

    async def shown(value):
        app = WalletApp(wallet.store, Node, value)
        async with app.run_test(size=(88, 30)) as pilot:
            app.query_one("#accounts", OptionList).focus()
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            return app.query_one("#account-detail", Static).render().plain

    def value(amount):
        return fiat.worth(Node(), "con_usd", fiat.Currency.EUR, amount)

    assert "1234.5 XIAN ≈ 154.31 EUR" in asyncio.run(shown(value))
    assert "≈" not in asyncio.run(shown(None))

    async def refuse(_amount):
        raise WalletError("price_unavailable", "There is no price for XIAN on this network yet.")

    text = asyncio.run(shown(refuse))
    assert "1234.5 XIAN" in text and "There is no price for XIAN" in text


def test_the_token_travels_in_the_file_of_all_accounts():
    from xian_wallet_cli.wallet_file import FileNetwork
    from xian_wallet_cli.wallet_import import dollar_token

    def network(token):
        return FileNetwork(id="a", name="a", rpcUrl="https://node.example", dollarToken=token)

    assert dollar_token(network("con_usd")) == "con_usd"
    assert dollar_token(network("  ")) is None
    assert dollar_token(network(None)) is None


def test_a_profile_saved_before_still_opens(wallet):
    old = NetworkProfile(name="old", url="https://node.example", network=NETWORK).model_dump()
    del old["dollar_token"]
    assert NetworkProfile.model_validate(old).dollar_token is None
