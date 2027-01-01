"""A review says what a chi limit above the need costs, as the other Xian wallets do."""

import io
import time

import pytest
from rich.console import Console

from xian_wallet_cli.domain import CallPlan, Network
from xian_wallet_cli.presentation import preview_data, render_preview, rows
from xian_wallet_cli.telegram import decision_text


def review(limit, *, estimate=4968, contract="currency", function="approve"):
    now = int(time.time())
    return CallPlan(
        network=Network(chain_id="test", first_block_hash="A" * 64),
        sender="a" * 64,
        nonce=1,
        chi_estimate=estimate,
        chi_limit=limit,
        created_at=now,
        expires_at=now + 300,
        contract=contract,
        function=function,
        kwargs={},
    )


def warning(plan):
    return dict(rows(plan)).get("Fee warning")


def test_a_limit_above_the_need_says_what_it_costs():
    assert warning(review(600, estimate=400)) == (
        "This chi limit leaves 200 chi unused. On paid networks half of unused chi is charged, "
        "about 100 more than the call needs (400 chi)."
    )


def test_a_limit_that_doubles_the_fee_says_how_far_off_it_is():
    assert warning(review(1_199, estimate=400)).startswith("This chi limit leaves 799")
    assert warning(review(1_200, estimate=400)).startswith("This chi limit is 3x")
    assert warning(review(50_000)) == (
        "This chi limit is 10x what the call needs (4,968 chi). "
        "On paid networks half of unused chi is charged, about 22,516 extra."
    )


@pytest.mark.parametrize(
    ("contract", "function", "accepted"),
    [
        ("currency", "approve", 11),
        ("validators", "undelegate", 21),
        ("validators", "claim_unbond", 121),
    ],
)
def test_the_margin_a_wallet_adds_itself_needs_no_warning(contract, function, accepted):
    call = {"contract": contract, "function": function}
    assert warning(review(4968 + accepted, **call)) is None
    assert warning(review(4968 + accepted + 1, **call))


def test_a_private_call_without_an_estimate_has_no_warning():
    assert warning(review(44_000, estimate=0)) is None


def test_every_review_shows_the_warning():
    plan = review(50_000)
    console = Console(file=(stream := io.StringIO()), width=400)
    render_preview(console, plan)
    for text in (stream.getvalue(), decision_text(plan)):
        assert warning(plan) in text
    assert preview_data(plan)["review"]["fields"]["Fee warning"] == warning(plan)
