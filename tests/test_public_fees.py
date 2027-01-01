"""Public wallet inputs, exact displayed fees and fee budgets use the same policy."""

import asyncio

import pytest
from conftest import NOTHING_SENT
from xian_py.exception import AbciError
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import chain, proposals, staking
from xian_wallet_cli.domain import Network, Plan, WalletError
from xian_wallet_cli.presentation import rows

SENDER = "a" * 64
RECIPIENT = "b" * 64
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
PAID = {"tx_fee_mode": "paid_metered", "chi_rate": 3, "max_tx_chi": 401}
FREE = {**PAID, "tx_fee_mode": "free_metered"}


class Client:
    def __init__(self):
        self.policy = None
        self.balance = "500.123456789"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        pass

    async def get_state(self, contract, variable, *keys):
        assert (contract, variable, *keys) == ("currency", "balances", SENDER)
        return ContractingDecimal(self.balance)

    async def get_fee_policy(self):
        if self.policy is None:
            raise AbciError("policy unavailable")
        return self.policy


class Node(chain.Rpc):
    async def identity(self):
        return NETWORK

    async def nonce(self, _sender):
        return 2


@pytest.fixture
def node(monkeypatch):
    rpc = Node("http://127.0.0.1:1")
    rpc.client = Client()
    rpc.simulation = {"status": 0, "chi_used": 400}

    async def simulate(url, payload, *, session):
        return rpc.simulation

    rpc.client.session = None
    monkeypatch.setattr(chain, "simulate_tx_async", simulate)
    return rpc


def quote(policy):
    return {
        **policy,
        "chi_rate": str(policy["chi_rate"]),
        "estimated_fee": "0" if policy == FREE else "133." + "3" * 30,
    }


def plan(rpc, limit=None):
    return asyncio.run(
        proposals.prepare_transfer(rpc, NOTHING_SENT, SENDER, RECIPIENT, "2", limit, 300)
    )


def maximum(rpc, limit=None):
    return asyncio.run(proposals.everything(rpc, SENDER, RECIPIENT, "currency", limit)).amount


def test_paid_preview_has_exact_estimate_and_full_reservation_without_changing_proposals(node):
    node.simulation.update(quote(PAID))
    proposed = plan(node)
    assert proposed.chi_limit == 401
    fields = dict(rows(proposed))
    assert fields["Estimated fee"] == "133." + "3" * 30 + " XIAN"
    assert fields["Fee reservation"] == "133." + "6" * 29 + "7 XIAN"
    stored = Plan.model_validate_json(proposed.model_dump_json())
    assert proposed.proposal_id == stored.proposal_id
    assert "Estimated fee" not in dict(rows(stored))
    assert "fee" not in proposed.model_dump_json()
    assert maximum(node) == "366.45679012"


def test_free_max_includes_dust_and_chi_limits_still_apply(node):
    node.simulation.update(quote(FREE))
    assert maximum(node) == node.client.balance
    node.client.balance = "0.00000000001"
    assert maximum(node) == node.client.balance
    assert dict(rows(plan(node)))["Estimated fee"] == "0 XIAN"
    with pytest.raises(WalletError, match="401"):
        plan(node, 402)


def test_old_node_uses_committed_policy_and_refuses_incomplete_quotes(node):
    node.client.policy = FREE
    assert maximum(node) == node.client.balance
    assert plan(node).chi_limit == 401
    assert maximum(node, 401) == node.client.balance
    with pytest.raises(WalletError, match="401"):
        maximum(node, 402)
    node.simulation["estimated_fee"] = "0"
    with pytest.raises(WalletError, match="fee policy"):
        plan(node)


def test_missing_policy_never_authorizes_a_free_transfer(node):
    with pytest.raises(WalletError, match="fee policy"):
        maximum(node)
    with pytest.raises(WalletError, match="fee policy"):
        plan(node)


def test_free_mode_reserves_nothing_for_staking_or_future_withdrawals(node):
    node.client.policy = FREE
    funds = asyncio.run(staking.read_funds(node.client, SENDER))
    assert funds.fee(400) == 0
    assert funds.fee(staking.TAKE_OUT_CHI * 3) == 0
    node.simulation.update(quote(FREE), max_tx_chi=1000)
    assert "Fee warning" not in dict(rows(plan(node, 1000)))


def test_max_checks_the_actual_nonce_and_final_budget_before_writing(node):
    node.client.policy = {**PAID, "max_tx_chi": 500}
    prepared = asyncio.run(proposals.everything(node, SENDER, RECIPIENT, "currency", None))
    proposed = plan(node)
    prepared.check(proposed)
    node.simulation["chi_used"] += 2
    with pytest.raises(WalletError, match="Prepare Max again"):
        prepared.check(plan(node))
    node.client.policy = FREE
    node.simulation["chi_used"] = 400
    with pytest.raises(WalletError, match="Prepare Max again"):
        prepared.check(plan(node))


def test_a_large_limit_and_an_extra_swap_margin_share_the_simulated_cap(node):
    node.simulation.update(quote(FREE), max_tx_chi=300_000, chi_used=220_000)
    assert plan(node).chi_limit == 220_002
    assert proposals.supplied_chi(220_000, "con_dex", "swapExactTokenForToken", 220_007) == 220_007


def test_free_balance_can_pay_exact_name_price(node):
    from xian_wallet_cli.names import require_price

    node.client.policy = FREE
    funds = asyncio.run(staking.read_funds(node.client, SENDER))
    require_price(funds, funds.balance, 401)
    with pytest.raises(WalletError, match="network fee"):
        require_price(funds.quoted(PAID), funds.balance, 401)


@pytest.mark.parametrize("chi", [False, True, 1.5, " 401", -1])
def test_bad_public_chi_is_never_coerced_to_a_budget(node, chi):
    node.client.policy = FREE
    node.simulation["chi_used"] = chi
    with pytest.raises(WalletError, match="invalid chi estimate"):
        plan(node)


def test_exact_paid_balance_covers_the_reservation_including_the_length_margin(node):
    node.client.policy = {**PAID, "max_tx_chi": 500}
    node.client.balance = "135"
    prepared = asyncio.run(proposals.everything(node, SENDER, RECIPIENT, "currency", None))
    # 400 simulated chi + 2 automatic + 1 for the length of the final amount.
    assert prepared.amount == "0.66666666"
    node.client.balance = "134.00000001"
    prepared = asyncio.run(proposals.everything(node, SENDER, RECIPIENT, "currency", 402))
    assert prepared.amount == "0.00000001"
    prepared.check(plan(node, 402))


@pytest.mark.parametrize("status", [False, 1])
def test_bad_public_status_cannot_become_a_successful_fee_quote(node, status):
    node.client.policy = FREE
    node.simulation["status"] = status
    with pytest.raises(WalletError, match="Simulation failed"):
        plan(node)


def test_a_balance_equal_to_the_reservation_leaves_nothing_for_the_recipient(node):
    node.client.policy = PAID
    node.client.balance = "133." + "6" * 29 + "7"
    with pytest.raises(WalletError, match="network fee"):
        maximum(node, 401)
    node.client.policy = FREE
    node.client.balance = "0." + "0" * 29 + "1"
    assert maximum(node, 401) == node.client.balance


def test_zero_public_work_does_not_remove_the_paid_margin(node):
    node.client.policy = PAID
    node.simulation["chi_used"] = 0
    proposed = plan(node)
    assert proposed.chi_limit == 2
    assert dict(rows(proposed))["Estimated fee"] == "0 XIAN"
    assert dict(rows(proposed))["Fee reservation"] == "0." + "6" * 29 + "7 XIAN"
    assert maximum(node) == "499.12345678"
