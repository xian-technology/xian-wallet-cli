"""Text from a proposal, contract or node must not steer the owner's terminal."""

import io
import time

import pytest
import typer
from rich.console import Console
from xian_py.wallet import Wallet

from xian_wallet_cli.cli import Output
from xian_wallet_cli.domain import CallPlan, Network
from xian_wallet_cli.presentation import render_preview, visible
from xian_wallet_cli.telegram import decision_text

ME = Wallet("11" * 32).public_key
# Clear the screen, write the clipboard, move left, start a line, reverse the reading direction.
STEERING = "con_x\x1b[2J\x1b]52;c;QUFB\x1b\\\x9b9D\rTo  me\nTo  me\u202e\u200b"
SHOWN = "con_x\\x1b[2J\\x1b]52;c;QUFB\\x1b\\\\x9b9D\\rTo  me\\nTo  me\\u202e\\u200b"


def call(contract, function, **kwargs):
    now = int(time.time())
    return CallPlan(
        network=Network(chain_id="test", first_block_hash="A" * 64),
        sender=ME,
        nonce=1,
        chi_estimate=1,
        chi_limit=2,
        created_at=now,
        expires_at=now + 300,
        contract=contract,
        function=function,
        kwargs=kwargs,
    )


def test_visible_escapes_everything_that_steers_a_terminal():
    assert visible(STEERING) == SHOWN
    assert visible("Zürich 日本 😀 1.5") == "Zürich 日本 😀 1.5"
    assert visible(5) == "5"


@pytest.mark.parametrize(
    "plan",
    [
        call("con_nft", "transfer", token_id=STEERING, to=STEERING),
        call("currency", "approve", amount=1, to=STEERING),
        call("currency", "transfer", amount=STEERING, to=STEERING),
        call("con_dex", "swapExactTokenForToken", src=STEERING, to=STEERING, pair=STEERING),
    ],
)
def test_reviews_show_steering_characters(plan):
    console = Console(file=(stream := io.StringIO()), width=400)
    render_preview(console, plan)
    for review in (stream.getvalue(), decision_text(plan)):
        assert SHOWN in review
        assert not {"\x1b", "\x9b", "\r", "\u202e", "\u200b"} & set(review)


def test_output_and_errors_show_steering_characters(capsys):
    output = Output(False, None, None, None)
    output.emit({"message": STEERING})
    with pytest.raises(typer.Exit):
        output.fail("simulation_failed", STEERING)
    out, err = capsys.readouterr()
    for text in (out, err):
        assert "\\x1b[2J" in text
        assert not {"\x1b", "\x9b", "\r", "\u202e"} & set(text)
