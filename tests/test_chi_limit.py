"""Without a chosen limit a proposal supplies the SDK's margin for its call."""

import asyncio

import pytest
from xian_py import chi_to_supply

from xian_wallet_cli.chain import prepare_call
from xian_wallet_cli.domain import Network

SENDER = "a" * 64
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)


class Node:
    async def identity(self):
        return NETWORK

    async def nonce(self, sender):
        return 3

    async def estimate(self, call):
        return 4968


def limit_of(contract, function, chosen=None):
    plan = asyncio.run(prepare_call(Node(), SENDER, contract, function, {}, chosen, 300))
    assert plan.chi_estimate == 4968
    return plan.chi_limit


@pytest.mark.parametrize("function", ["undelegate", "unbond_self", "claim_unbond"])
def test_a_validator_withdrawal_gets_the_larger_margin(function):
    assert limit_of("validators", function) == 5088
    assert limit_of("validators", function) == chi_to_supply(4968, "validators", function)


def test_other_calls_keep_the_small_margin_and_a_chosen_limit_wins():
    assert limit_of("validators", "delegate") == 4970
    assert limit_of("validators", "undelegate", chosen=4968) == 4968
