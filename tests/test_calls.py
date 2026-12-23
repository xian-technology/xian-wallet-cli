import asyncio
import json

import pytest
from xian_py.wallet import Wallet

from xian_wallet_cli import chain
from xian_wallet_cli.domain import CallPlan, Network, WalletError, sign_plan, verify_approval

SENDER = Wallet("ab" * 32)
RECIPIENT = Wallet("cd" * 32).public_key


def test_general_call_preserves_typed_values_in_signature():
    plan = CallPlan(
        network=Network(chain_id="test", first_block_hash="A" * 64),
        sender=SENDER.public_key,
        nonce=2,
        chi_estimate=500,
        chi_limit=501,
        created_at=1,
        expires_at=300,
        contract="con_example",
        function="transfer",
        kwargs={"amount": {"__fixed__": "1.000000000000000000000000000001"}, "to": RECIPIENT},
    )
    approval = sign_plan(plan, SENDER, 2)
    payload = json.loads(verify_approval(plan, approval).json_bytes)["payload"]
    assert payload["kwargs"] == plan.kwargs
    assert payload["contract"] == "con_example"


@pytest.mark.parametrize("ask", ["call", "estimate"])
@pytest.mark.parametrize(
    ("result", "text"),
    [
        ("AssertionError('Not enough coins to send.')", "Not enough coins to send."),
        ('AssertionError("It isn\'t yours.")', "It isn't yours."),
        ("AssertionError('Too late.',)", "Too late."),
        ("KeyError('x') while loading", "KeyError('x') while loading"),
        ("out of chi", "out of chi"),
        (None, "Simulation failed."),
    ],
)
def test_refusal_is_said_without_the_python_around_it(monkeypatch, ask, result, text):
    async def refuse(*_args, **_kwargs):
        return {"status": 1, "result": result}

    monkeypatch.setattr(chain, "simulate_tx_async", refuse)
    node = chain.Rpc("http://127.0.0.1:1")
    call = {"contract": "currency", "function": "transfer", "kwargs": {}, "sender": "0" * 64}
    asked = node.call(**call) if ask == "call" else node.estimate(call)
    with pytest.raises(WalletError) as failure:
        asyncio.run(asked)
    assert (failure.value.code, str(failure.value)) == ("simulation_failed", text)
