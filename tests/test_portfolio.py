"""The balances of an account, with the tokens somebody sent and nobody has added yet."""

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
from xian_py.exception import XianException
from xian_py.models import TokenBalancePage

from xian_wallet_cli import cli
from xian_wallet_cli.domain import Network

ME = "ab" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)


class Node:
    def __init__(self):
        self.client, self.index, self.asked = self, True, []
        self.held = [("currency", "XIAN", "5"), ("con_gold", "GOLD", "7"), ("con_new", "NEW", "9")]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def identity(self):
        return NETWORK

    async def balance(self, _address, contract):
        return next(amount for name, _, amount in self.held if name == contract)

    async def get_token_balances(self, address, *, limit, offset):
        self.asked.append(offset)
        if not self.index:
            raise XianException("BDS is not enabled")
        rows = [
            {"contract": contract, "symbol": symbol, "name": None, "balance": balance}
            for contract, symbol, balance in self.held[offset : offset + limit]
        ]
        return TokenBalancePage.from_dict({"items": rows, "total": len(self.held)})


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    node = Node()
    monkeypatch.setattr(cli, "Rpc", lambda _url: node)

    def text(*args):
        result = CliRunner().invoke(cli.app, ["--home", str(tmp_path / "home"), *args])
        assert result.exit_code == 0, result.output
        return result.output

    text("token", "watch", "gold", "con_gold")
    return SimpleNamespace(
        node=node, text=text, data=lambda: json.loads(text("--json", "portfolio", ME))["data"]
    )


def test_shows_tokens_that_were_never_added(wallet):
    data = wallet.data()
    assert [row["contract"] for row in data["balances"]] == ["currency", "con_gold"]
    assert data["found"] == [{"contract": "con_new", "asset": "NEW", "amount": "9"}]
    shown = wallet.text("portfolio", ME)
    assert "gold  7" in shown and "NEW (con_new)  9" in shown
    # Anyone can give a token any name.
    assert "token watch" in shown and "Add only those you expect" in shown
    wallet.text("token", "watch", "new", "con_new")
    assert wallet.data()["found"] == []
    assert "never added" not in wallet.text("portfolio", ME)


def test_says_that_the_node_cannot_know(wallet):
    wallet.node.index = False
    assert wallet.data()["found"] is None
    assert wallet.data()["balances"][1]["amount"] == "7"
    assert "keeps no history" in wallet.text("portfolio", ME)


def test_reads_all_pages(wallet):
    wallet.node.held += [(f"con_{number}", "", "1") for number in range(250)]
    wallet.node.held += [("con_new", "NEW", "9"), ("con_none", "N", None)]
    found = {row["contract"]: row for row in wallet.data()["found"]}
    assert len(found) == 252 and wallet.node.asked == [0, 200]
    assert found["con_7"]["asset"] == "con_7" and found["con_none"]["amount"] is None


def test_an_outside_name_cannot_steer_the_terminal(wallet):
    wallet.node.held[2] = ("con_new", "\x1b[2JXIAN", "9")
    assert "\\x1b[2JXIAN (con_new)" in wallet.text("portfolio", ME)
