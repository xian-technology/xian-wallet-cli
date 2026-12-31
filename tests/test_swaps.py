"""Swaps over several pools and with tokens that take a fee of their own."""

import json
from datetime import UTC, datetime
from fractions import Fraction
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
from xian_py.exception import XianException
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import cli
from xian_wallet_cli.chain_apps import minimum_output
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.state import Store

ME, BOB = Wallet("11" * 32).public_key, "ab" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
XIAN, A, B, C, TAX = "currency", "con_a", "con_b", "con_c", "con_tax"


def decimal(value):
    return ContractingDecimal(str(int(value * 10**12) / 10**12))


class Node:
    """A node with the DEX: pools as (token0, token1, reserve0, reserve1), numbered from 1."""

    def __init__(self, *pools):
        self.client, self.pools = self, list(pools)
        self.fee, self.taxes, self.flagged, self.approved = 30, {}, set(), "1000"
        self.known = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def identity(self):
        return NETWORK

    async def nonce(self, _sender):
        return 0

    async def estimate(self, call):
        await self.call(call["contract"], call["function"], call["kwargs"], sender=ME)
        return 500

    async def lookup(self, _tx_hash):
        return None

    async def state(self, contract, variable, *keys):
        return await self.get_state(contract, variable, *keys)

    async def get_state(self, contract, variable, *keys):
        match contract, variable, keys:
            case "con_pairs", "pairs_num", ():
                return len(self.pools) if self.known else None
            case "con_pairs", "pairs", (number, field):
                place = ("token0", "token1", "reserve0", "reserve1").index(field)
                return self.pools[int(number) - 1][place]
            case "con_dex", "fee_on_transfer_tokens", (token,):
                return token in self.flagged
            case _, "approvals", (account, "con_dex"):
                assert account == ME
                return ContractingDecimal(self.approved)
        raise AssertionError((contract, variable, keys))

    async def call(self, contract, function, kwargs, *, sender=None):
        if contract == "con_nameservice":
            return None
        if function == "getTradeFeeBps":
            assert kwargs == {"account": ME}
            return self.fee
        assert contract == "con_dex" and sender == ME
        amount, source = Fraction(kwargs["amountIn"]["__fixed__"]), kwargs["src"]
        path = kwargs["path"]
        if function == "getAmountsOut":
            return [decimal(item) for item in self.amounts(amount, source, path)[0]]
        assert function == "swapExactTokensForTokens" and kwargs["to"] in (ME, BOB)
        if Fraction(self.approved) < amount:
            raise WalletError("simulation_failed", "Not enough coins approved to send!")
        amounts, token = self.amounts(amount * self.kept(source), source, path)
        received = amounts[-1] * self.kept(token)
        if received < Fraction(kwargs["amountOutMin"]["__fixed__"]):
            raise WalletError("simulation_failed", "SNAKX: INSUFFICIENT_OUTPUT_AMOUNT")
        return decimal(received)

    def kept(self, token):
        return 1 - Fraction(self.taxes.get(token, 0), 100)

    def amounts(self, amount, token, path):
        amounts = [amount]
        for number in path:
            token0, token1, reserve0, reserve1 = self.pools[number - 1]
            assert token in (token0, token1)
            forward = token == token0
            into, out = (reserve0, reserve1) if forward else (reserve1, reserve0)
            paid = amounts[-1] * (10_000 - self.fee) / 10_000
            amounts.append(paid * out / (into + paid))
            token = token1 if forward else token0
        return amounts, token


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    store = Store(tmp_path / "home")

    def use(node):
        monkeypatch.setattr(cli, "Rpc", lambda _url: node)
        return node

    def run(*args, code=0):
        result = CliRunner().invoke(cli.app, ["--home", str(store.home), "--json", *args])
        assert result.exit_code == code, result.output
        answer = json.loads(result.output)
        return answer["error"] if code else answer["data"]

    def quote(source, target, amount="10", code=0):
        return run("dex", "quote", source, target, amount, "--from", ME, code=code)

    def prepare(source, target, amount="10", slippage="100", code=0):
        out = tmp_path / f"{len(list(tmp_path.iterdir()))}.plan"
        data = run("dex", "prepare", source, target, amount, "--from", ME, "--to", BOB,
                   "--slippage-bps", slippage, "--out", str(out), code=code)  # fmt: skip
        assert out.exists() is (code == 0)
        return data if code else (data, json.loads(out.read_text()), out)

    return SimpleNamespace(use=use, run=run, quote=quote, prepare=prepare)


LINE = ((XIAN, A, 1000, 1000), (A, B, 1000, 1000), (B, C, 1000, 1000))


def test_a_quote_must_belong_to_the_network_of_the_proposal(wallet):
    node = wallet.use(Node(*LINE))
    restarted = NETWORK.model_copy(update={"first_block_hash": "B" * 64})
    networks = iter([NETWORK])

    async def identity():
        return next(networks, restarted)

    node.identity = identity
    assert wallet.prepare(XIAN, C, code=2)["code"] == "network_mismatch"


def test_swaps_over_several_pools(wallet):
    wallet.use(Node(*LINE))
    quote = wallet.quote(XIAN, C)
    assert (quote["path"], quote["route"]) == ([1, 2, 3], [XIAN, A, B, C])
    data, plan, _ = wallet.prepare(XIAN, C)
    assert (plan["contract"], plan["function"]) == ("con_dex", "swapExactTokensForTokens")
    args = plan["kwargs"]
    assert (args["path"], args["src"], args["to"]) == ([1, 2, 3], XIAN, BOB)
    assert args["amountIn"] == {"__fixed__": "10"}
    expected = Fraction(quote["quoted_output"]) * 99 / 100
    assert 0 <= expected - Fraction(args["amountOutMin"]["__fixed__"]) < Fraction(1, 10**20)
    # The proposal has numbers of pools; the approver's node says which token comes out.
    fields = data["review"]["fields"]
    assert fields["Minimum received"].endswith(" con_c") and fields["Recipient"] == BOB
    assert fields["Route"] == "currency > con_a > con_b > con_c"


@pytest.mark.parametrize(
    "reserve, fee, path",
    # Another pool costs another fee, so a price that is 0.1 % worse is still better.
    [(10**6, 30, [2]), (10**5, 30, [1, 3]), (999_000, 30, [2]), (999_000, 0, [1, 3])],
)
def test_takes_the_route_that_brings_the_most(wallet, reserve, fee, path):
    node = wallet.use(
        Node((XIAN, A, 10**6, 10**6), (B, XIAN, reserve, 10**6), (A, B, 10**6, 10**6))
    )
    node.fee = fee
    assert wallet.quote(XIAN, B)["path"] == path


def test_no_more_than_three_pools_and_no_empty_ones(wallet):
    wallet.use(Node(*LINE, (C, "con_d", 1000, 1000)))
    assert wallet.quote(XIAN, "con_d", code=2)["code"] == "pair_not_found"
    wallet.use(Node((XIAN, A, 0, 0)))
    for amount in ("10", "0." + "0" * 29 + "1"):
        assert wallet.quote(XIAN, A, amount, code=2)["code"] == "pair_not_found"
    node = wallet.use(Node(*LINE))
    node.known = False
    assert wallet.quote(XIAN, A, code=2)["code"] == "pair_not_found"
    assert wallet.quote(XIAN, XIAN, code=2)["code"] == "invalid_pair"


def test_never_goes_through_a_token_with_a_fee(wallet):
    pools = (XIAN, TAX, 10**6, 10**6), (TAX, B, 10**6, 10**6), (XIAN, B, 1000, 100)
    node = wallet.use(Node(*pools))
    assert wallet.quote(XIAN, B)["path"] == [1, 2]
    node.flagged = {TAX}
    assert wallet.quote(XIAN, B)["path"] == [3]


@pytest.mark.parametrize("source, target", [(XIAN, TAX), (TAX, XIAN)])
def test_counts_the_fee_of_the_token_itself(wallet, source, target):
    node = wallet.use(Node((XIAN, TAX, 10**6, 10**6)))
    before = Fraction(wallet.quote(source, target)["quoted_output"])
    node.taxes, node.flagged = {TAX: 10}, {TAX}
    quote = wallet.quote(source, target)
    assert (quote["fee_tokens"], quote["includes_token_fees"]) == ([TAX], True)
    assert Fraction(quote["quoted_output"]) / before == pytest.approx(0.9, abs=0.001)
    # One percent of slippage is enough although the token takes ten.
    _, plan, _ = wallet.prepare(source, target)
    minimum = Fraction(plan["kwargs"]["amountOutMin"]["__fixed__"])
    assert minimum / Fraction(quote["quoted_output"]) == pytest.approx(0.99, abs=0.001)


def test_says_when_the_fee_of_the_token_is_not_included(wallet):
    node = wallet.use(Node((XIAN, TAX, 10**6, 10**6)))
    node.taxes, node.flagged, node.approved = {TAX: 10}, {TAX}, "0"
    quote = wallet.quote(XIAN, TAX)
    assert quote["includes_token_fees"] is False
    assert wallet.prepare(XIAN, TAX, code=2)["code"] == "allowance_required"
    node.flagged = set()
    assert wallet.quote(XIAN, TAX)["includes_token_fees"] is True


def test_a_swap_that_would_fail_is_not_prepared(wallet):
    node = wallet.use(Node((XIAN, TAX, 10**6, 10**6)))
    node.taxes, node.flagged = {TAX: 100}, {TAX}
    assert wallet.prepare(XIAN, TAX, code=2)["code"] == "invalid_quote"


@pytest.mark.parametrize("function", ["swapExactTokenForToken", "swapExactTokensForTokens"])
def test_the_review_says_when_it_cannot_name_the_token(wallet, function):
    from xian_wallet_cli.domain import CallPlan
    from xian_wallet_cli.presentation import preview_data

    route = {"pair": 1} if function == "swapExactTokenForToken" else {"path": [1]}
    call = CallPlan(
        network=NETWORK, sender=ME, nonce=0, chi_estimate=1, chi_limit=1, created_at=1,
        expires_at=2, contract="con_dex", function=function,
        kwargs={"amountIn": 5, "amountOutMin": 4, "src": XIAN, "to": BOB, **route},
    )  # fmt: skip
    review = preview_data(call)["review"]
    assert (review["title"], review["summary"]) == ("Review swap", "5 currency")
    assert "couldn't read which token" in review["fields"]["Warning"]
    facts = {"Token": A, "Route": f"{XIAN} > {A}", "Registered name": "bob"}
    fields = preview_data(call, facts)["review"]["fields"]
    assert fields["Minimum received"] == f"4 {A}" and fields["Registered name"] == "bob"
    assert "Warning" not in fields and "Token" not in fields


@pytest.mark.parametrize("path", [[2], [9], "x", None])
def test_a_forged_route_is_never_named(wallet, path):
    import asyncio

    from xian_wallet_cli.domain import CallPlan
    from xian_wallet_cli.review_facts import read_facts

    node = Node((XIAN, A, 1000, 1000), (B, C, 1000, 1000))

    async def pair(contract, variable, *keys):
        try:
            return await Node.get_state(node, contract, variable, *keys)
        except IndexError:
            return None

    node.state = pair
    call = CallPlan(
        network=NETWORK, sender=ME, nonce=0, chi_estimate=1, chi_limit=1, created_at=1,
        expires_at=2, contract="con_dex", function="swapExactTokensForTokens",
        kwargs={"amountIn": 5, "amountOutMin": 4, "src": XIAN, "to": BOB, "path": path},
    )  # fmt: skip
    assert "Token" not in asyncio.run(read_facts(lambda: node, call))


def test_a_node_that_fails_is_no_missing_route(wallet):
    node = wallet.use(Node(*LINE))

    async def down(*_args):
        raise XianException("down")

    node.get_state = down
    assert wallet.quote(XIAN, A, code=2)["code"] == "rpc_error"


def test_an_amount_the_token_cannot_hold_is_refused(wallet):
    node = wallet.use(Node(*LINE))
    exact = node.amounts
    node.amounts = lambda amount, *rest: exact(Fraction(int(amount)), *rest)
    assert wallet.quote(XIAN, A, "10.5", code=2)["code"] == "token_precision"


def test_only_a_refused_swap_leaves_the_fee_open(wallet):
    node = wallet.use(Node((XIAN, TAX, 10**6, 10**6)))
    node.flagged, swap = {TAX}, node.call

    async def call(contract, function, kwargs, **options):
        if function == "swapExactTokensForTokens":
            raise WalletError("network_mismatch", "Another network.")
        return await swap(contract, function, kwargs, **options)

    node.call = call
    assert wallet.quote(XIAN, TAX, code=2)["code"] == "network_mismatch"


def test_a_swap_gets_room_for_a_pool_that_moves(wallet):
    # Another trade before this one makes the numbers longer, and longer numbers cost more.
    wallet.use(Node(*LINE))
    _, plan, _ = wallet.prepare(XIAN, C)
    assert (plan["chi_estimate"], plan["chi_limit"]) == (500, 510)


def test_no_route_visits_a_token_twice():
    from xian_wallet_cli.routes import Pool, routes_between

    pools = [Pool(1, XIAN, A), Pool(2, XIAN, B), Pool(3, A, B), Pool(4, B, C)]
    found = [route.path for route in routes_between(pools, XIAN, B)]
    assert found == [[2], [1, 3]]


def test_the_swap_runs_out_with_its_proposal(wallet):
    wallet.use(Node(*LINE))
    _, plan, _ = wallet.prepare(XIAN, A)
    deadline = datetime(*plan["kwargs"]["deadline"]["__time__"], tzinfo=UTC).timestamp()
    assert abs(deadline - plan["expires_at"]) <= 2


def test_refuses_a_swap_without_a_minimum():
    with pytest.raises(WalletError, match="positive minimum"):
        minimum_output("1", 10_000)


def test_ranks_with_the_formula_of_the_pools():
    from xian_wallet_cli.permissions import units
    from xian_wallet_cli.routes import Pool, Route, expected_output

    route = Route((Pool(1, XIAN, A),), (XIAN, A))
    reserves = {("pairs", 1, "reserve0"): 100, ("pairs", 1, "reserve1"): 300}
    # 100 more into a pool of 100 brings half of the other side.
    assert expected_output(route, reserves, units("100"), 0) == units("150")
