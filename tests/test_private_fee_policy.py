import asyncio
import base64
import json

import pytest
from conftest import NOTHING_SENT

from xian_wallet_cli import chain, proposals
from xian_wallet_cli.domain import NATIVE_POOL, CallPlan, Network, WalletError, sign_plan

NETWORK = Network(chain_id="local", first_block_hash="A" * 64)
POLICY = {"tx_fee_mode": "paid_metered", "max_tx_chi": 300_000, "max_block_chi": 500_000}
ALLOWANCE = {"to": NATIVE_POOL, "amount": {"__fixed__": "1"}}


class Node:
    def __init__(self):
        self.policy = POLICY
        self.network = NETWORK
        self.estimate_chi = 299_999
        self.simulated = []

    async def identity(self):
        return self.network

    async def fee_policy(self):
        return self.policy

    async def nonce(self, _sender):
        return 0

    async def state(self, *_keys):
        raise OSError("This node does not tell what a payment costs")

    async def estimate(self, call):
        self.simulated.append(call)
        return self.estimate_chi


def allowance(node, limit):
    return asyncio.run(
        proposals.prepare_call(
            node, NOTHING_SENT, "a" * 64, "currency", "approve", ALLOWANCE, limit, 300
        )
    )


@pytest.mark.parametrize("operation", ["deposit", "pay", "withdraw"])
def test_scoped_record_checks_dynamic_boundary_without_simulation(operation):
    node = Node()

    def prepare(limit):
        return asyncio.run(
            proposals.prepare_call(
                node,
                NOTHING_SENT,
                "a" * 64,
                NATIVE_POOL,
                operation,
                {"record": "YQ=="},
                limit,
                300,
                pool_id="bb" * 32,
            )
        )

    assert prepare(300_000).chi_limit == 300_000
    with pytest.raises(WalletError, match="300000"):
        prepare(300_001)
    assert not node.simulated


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {},
        {**POLICY, "extra": 1},
        {**POLICY, "tx_fee_mode": "free_metered"},
        {**POLICY, "max_tx_chi": True},
        {**POLICY, "max_tx_chi": "30"},
        {**POLICY, "max_tx_chi": 0},
        {**POLICY, "max_block_chi": 123},
        {**POLICY, "max_block_chi": 10_000_001},
        {**POLICY, "max_block_chi": 2_000_000, "max_tx_chi": 1_000_001},
    ],
)
def test_unusable_committed_policy_fails_closed(invalid):
    node = Node()
    node.policy = invalid
    with pytest.raises(WalletError, match="fee policy"):
        allowance(node, 300_000)


def test_allowance_preserves_estimate_and_caps_headroom_and_explicit_limit():
    node = Node()
    assert allowance(node, None).chi_limit == 300_000
    assert allowance(node, 300_000).chi_estimate == 299_999
    with pytest.raises(WalletError, match="300000"):
        allowance(node, 300_001)
    node.estimate_chi = 300_001
    with pytest.raises(WalletError, match="300000"):
        allowance(node, None)
    assert all(call["kwargs"] == ALLOWANCE for call in node.simulated)


def test_forged_allowance_proposal_requires_current_fee_policy_before_signing():
    node = Node()
    plan = allowance(node, 300_000)
    handoff = CallPlan.model_validate({**plan.model_dump(), "chi_limit": 300_001})
    limit = asyncio.run(chain.current_private_fee_limit(node, NETWORK))
    for trusted in (None, limit):
        with pytest.raises(WalletError, match="fee policy|300000"):
            sign_plan(handoff, object(), chain.now(), fee_limit=trusted)
    with pytest.raises(WalletError, match="network"):
        sign_plan(
            plan.model_copy(
                update={"network": NETWORK.model_copy(update={"first_block_hash": "B" * 64})}
            ),
            object(),
            chain.now(),
            fee_limit=limit,
        )


def test_policy_read_is_bound_to_both_network_identifiers():
    node = Node()

    async def change_genesis():
        node.network = Network(chain_id="local", first_block_hash="B" * 64)
        return POLICY

    node.fee_policy = change_genesis
    with pytest.raises(WalletError, match="network"):
        allowance(node, 300_000)


def test_rpc_reads_only_committed_policy_key(monkeypatch):
    rpc = chain.Rpc("http://127.0.0.1:26657")
    response = {
        "info": "dict",
        "height": "7",
        "key": base64.b64encode(b"__fee_policy").decode(),
        "value": base64.b64encode(json.dumps(POLICY).encode()).decode(),
    }

    async def query(url, path, *, session):
        assert path == "/get/__fee_policy"
        return {"result": {"response": response}}

    monkeypatch.setattr(chain, "abci_query_async", query)
    assert asyncio.run(rpc.fee_policy()) == POLICY
    for field, invalid in (("height", "0"), ("key", ""), ("info", "str"), ("value", "garbled")):
        old = response[field]
        response[field] = invalid
        with pytest.raises(WalletError, match="fee policy"):
            asyncio.run(rpc.fee_policy())
        response[field] = old


def test_generic_prepare_checks_only_the_native_xian_pool_allowance():
    from xian_wallet_cli.domain import UnsignedPayload

    node = Node()
    node.policy = None
    node.estimate_chi = 400
    payload = UnsignedPayload(
        chain_id="local",
        sender="a" * 64,
        nonce=0,
        contract="currency",
        function="approve",
        kwargs=ALLOWANCE,
        chi_supplied=450,
    )
    with pytest.raises(WalletError, match="fee policy"):
        asyncio.run(proposals.prepare_payload(node, NOTHING_SENT, payload))
    for other in (
        payload.model_copy(update={"contract": "con_token"}),
        payload.model_copy(update={"kwargs": {**ALLOWANCE, "to": "b" * 64}}),
    ):
        assert asyncio.run(proposals.prepare_payload(node, NOTHING_SENT, other)).chi_limit == 450


def test_lowered_limit_stops_previously_prepared_inbox_and_explicit_signing(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from xian_py.wallet import Wallet

    from xian_wallet_cli import cli
    from xian_wallet_cli.permissions import decide, enqueue
    from xian_wallet_cli.state import Store

    node = Node()
    signer = Wallet("ab" * 32)
    store = Store(tmp_path / "state")
    plan = asyncio.run(
        proposals.prepare_call(
            node, NOTHING_SENT, signer.public_key, "currency", "approve", ALLOWANCE, 300_000, 300
        )
    )
    file = tmp_path / "plan"
    file.write_text(plan.model_dump_json())
    node.policy = {**POLICY, "max_tx_chi": 200_000}
    fee_limit = asyncio.run(chain.current_private_fee_limit(node, NETWORK))
    enqueue(store, plan)
    with pytest.raises(WalletError, match="200000"):
        decide(store, plan.proposal_id, signer, fee_limit=fee_limit)
    monkeypatch.setattr(cli.Output, "node", lambda self: node)
    monkeypatch.setattr(cli, "choose_signer", lambda *args: signer)
    out = tmp_path / "approval"
    result = CliRunner().invoke(
        cli.app, ["--json", "approve", str(file), "--out", str(out), "--yes"]
    )
    assert json.loads(result.stdout)["error"]["code"] == "chi_limit_too_high"
    assert not out.exists()
    node.policy = POLICY
    result = CliRunner().invoke(
        cli.app, ["--json", "approve", str(file), "--out", str(out), "--yes"]
    )
    assert result.exit_code == 0 and out.is_file()
    node.policy = {**POLICY, "max_tx_chi": 200_000}
    result = CliRunner().invoke(
        cli.app, ["--json", "approve", str(file), "--out", str(tmp_path / "again"), "--yes"]
    )
    assert json.loads(result.stdout)["error"]["code"] == "chi_limit_too_high"
    assert not (tmp_path / "again").exists()


def test_changed_policy_after_owner_review_stops_bearer_and_keeps_wallet(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from typer.testing import CliRunner

    from xian_wallet_cli import cli, shielded

    node = Node()
    monkeypatch.setattr(cli.Output, "node", lambda self: node)

    async def history(*args):
        return {"pool_id": "bc" * 32}, {"height": 10}

    monkeypatch.setattr(shielded, "finalized_history", history)

    def reviewed(*args):
        node.policy = {**POLICY, "max_tx_chi": 200_000}

    monkeypatch.setattr(shielded, "owner_review", reviewed)
    monkeypatch.setattr(
        shielded,
        "execute",
        lambda *a, **k: pytest.fail("Created a bearer above the new policy limit"),
    )

    @contextmanager
    def lock(*args):
        yield {}

    monkeypatch.setattr(shielded, "locked_backup", lock)
    monkeypatch.setattr(shielded, "password_for", lambda *a, **k: "fixture")
    result = CliRunner().invoke(
        cli.app,
        [
            "--json",
            "private",
            "withdraw",
            str(tmp_path / "wallet"),
            "--from",
            "ab" * 32,
            "--amount",
            "1",
            "--to",
            "ba" * 32,
            "--chi-limit",
            "300000",
            "--authorize-record",
            "--out",
            str(tmp_path / "plan"),
        ],
    )
    assert json.loads(result.stdout)["error"]["code"] == "chi_limit_too_high"
    assert not (tmp_path / "plan").exists()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {**ALLOWANCE, "record": "opaque private record"},
        {**ALLOWANCE, "amount": {"__fixed__": "1", "record": "opaque private record"}},
        {**ALLOWANCE, "amount": "opaque private record"},
    ],
)
def test_generic_allowance_never_sends_unexpected_data_for_simulation(bad_kwargs):
    from xian_wallet_cli.domain import UnsignedPayload

    node = Node()
    payload = UnsignedPayload(
        chain_id="local",
        sender="a" * 64,
        nonce=0,
        contract="currency",
        function="approve",
        kwargs=bad_kwargs,
        chi_supplied=300000,
    )
    with pytest.raises(WalletError, match="public allowance|XIAN amount"):
        asyncio.run(proposals.prepare_payload(node, NOTHING_SENT, payload))
    assert not node.simulated


def test_rpc_allowance_quote_sends_only_public_fields_and_validates_node_cost(monkeypatch):
    rpc = chain.Rpc("http://127.0.0.1:26657")
    call = dict(sender="a" * 64, contract="currency", function="approve", kwargs=ALLOWANCE, nonce=3)
    simulation = {"chi_used": "18", "status": 0}

    async def simulate(url, payload, *, session):
        assert payload == {key: call[key] for key in ("sender", "contract", "function", "kwargs")}
        return simulation

    monkeypatch.setattr(chain, "simulate_tx_async", simulate)
    assert asyncio.run(rpc.estimate({**call, "record": "opaque private record"})) == 18
    for invalid in [True, 0, "0", 1.5, None, "018"]:
        simulation["chi_used"] = invalid
        with pytest.raises(WalletError, match="estimate"):
            asyncio.run(rpc.estimate(call))
