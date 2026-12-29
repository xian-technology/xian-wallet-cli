import json
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from xian_wallet_cli import apps
from xian_wallet_cli.chain import Rpc
from xian_wallet_cli.cli import app
from xian_wallet_cli.domain import Network

ROOT = Path(__file__).parents[1]
SDK_LIST = ROOT.parent / "xian-js/packages/client/src/apps.ts"
CHAIN = Network(chain_id="test-chain", first_block_hash="A" * 64)
ADDRESSES = {"test-chain": {"hub": "https://hub.example", "snakx": "https://swap.example"}}


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    monkeypatch.setitem(apps.LISTED, "addresses", ADDRESSES)

    async def identity(self):
        return CHAIN

    monkeypatch.setattr(Rpc, "identity", identity)

    def run(*args):
        result = CliRunner().invoke(app, ["--home", str(tmp_path / "wallet"), *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    return run


def test_lists_the_apps_of_the_network_in_the_order_of_the_other_wallets(wallet):
    data = json.loads(wallet("--json", "apps"))["data"]
    assert data == {
        "chain_id": "test-chain",
        "apps": [
            {
                "name": "SnakX",
                "about": "Trade tokens",
                "url": "https://swap.example",
                "for_developers": False,
            },
            {
                "name": "Xian Hub",
                "about": "Find ready-made contracts",
                "url": "https://hub.example",
                "for_developers": True,
            },
        ],
    }


def test_shows_people_the_name_the_purpose_and_the_address(wallet):
    assert wallet("apps").splitlines() == [
        "Xian apps",
        "  SnakX     Trade tokens               https://swap.example",
        "For developers",
        "  Xian Hub  Find ready-made contracts  https://hub.example",
    ]


def test_the_mainnet_has_all_of_them():
    found = apps.apps_on("xian-mainnet-1")
    assert [app["name"] for app in found] == [app["name"] for app in apps.LISTED["apps"]]
    assert found[0]["url"] == "https://dex.xian.technology"


def test_needs_no_node_for_a_saved_network(wallet, monkeypatch):
    pinned = ["--chain-id", "test-chain", "--first-block-hash", "A" * 64]
    wallet("network", "add", "home", "http://127.0.0.1:26657", *pinned)
    wallet("network", "use", "home")

    async def offline(self):
        raise AssertionError("asked the node")

    monkeypatch.setattr(Rpc, "identity", offline)
    assert "SnakX" in wallet("apps")


def test_says_so_when_the_network_has_no_apps(wallet, monkeypatch):
    monkeypatch.setitem(apps.LISTED, "addresses", {})
    assert wallet("apps") == "No apps on this network yet.\n"
    assert json.loads(wallet("--json", "apps"))["data"]["apps"] == []


@pytest.mark.skipif(
    not SDK_LIST.exists() or shutil.which("node") is None, reason="needs xian-js beside it"
)
def test_the_list_is_the_one_of_the_other_wallets():
    done = subprocess.run(
        ["node", ROOT / "scripts/sync-apps.mjs", "--check"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
