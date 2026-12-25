import asyncio
import json
from datetime import UTC, datetime
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner
from xian_py import transaction
from xian_py.exception import RpcError, TransportError
from xian_py.models import IndexedEvent, TransactionReceipt

from xian_wallet_cli import chain, cli
from xian_wallet_cli.domain import Network, Plan, WalletError
from xian_wallet_cli.presentation import render_preview


@pytest.mark.parametrize(
    "url",
    ["https://example.org", "http://localhost/node", "http://u:p@127.0.0.1", "http://[::1]:99999"],
)
def test_rpc_refuses_unsupported_endpoints(url):
    with pytest.raises(WalletError, match="loopback"):
        chain.Rpc(url)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:26657/", "http://[::1]:26657", "http://localhost"]
)
def test_rpc_accepts_loopback_endpoints(url):
    assert chain.Rpc(url).url == url.rstrip("/")


@pytest.mark.parametrize(
    ("catching_up", "header_chain", "error"),
    [(False, "testnet", None), (False, "other", "first block"), (True, "testnet", "synced chain")],
)
def test_node_identity_requires_synced_chain_and_matching_first_block(
    monkeypatch, catching_up, header_chain, error
):
    class Client:
        session = object()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_node_status(self):
            return SimpleNamespace(catching_up=catching_up, network="testnet")

    async def get_block(url, height, *, session):
        assert height == 1
        return {
            "result": {
                "block_id": {"hash": "A" * 64},
                "block": {"header": {"chain_id": header_chain}},
            }
        }

    monkeypatch.setattr(chain, "get_block_async", get_block)
    rpc = chain.Rpc("http://localhost")
    rpc.client = Client()
    if error:
        with pytest.raises(WalletError, match=error):
            asyncio.run(rpc.identity())
    else:
        assert asyncio.run(rpc.identity()) == Network(chain_id="testnet", first_block_hash="A" * 64)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ({"__fixed__": "1.000000000000000000000000000001"}, "1.000000000000000000000000000001"),
        ({"__big_int__": "9007199254740993"}, "9007199254740993"),
        (7, "7"),
    ],
)
def test_incoming_formats_exact_indexed_transfer_amounts(monkeypatch, amount, expected):
    rpc = chain.Rpc("http://localhost")
    recipient = "1" * 64

    async def get_bds_status():
        return SimpleNamespace(indexed_height=15)

    async def list_events(contract, event, *, limit, offset):
        assert (contract, event, limit, offset) == ("currency", "Transfer", 1, 3)
        return [
            IndexedEvent.from_dict(
                {
                    "id": 4,
                    "tx_hash": "A" * 64,
                    "block_height": 14,
                    "data_indexed": json.dumps({"from": "2" * 64, "to": recipient}),
                    "data": json.dumps({"amount": amount}),
                }
            )
        ]

    monkeypatch.setattr(rpc.client, "get_bds_status", get_bds_status)
    monkeypatch.setattr(rpc.client, "list_events", list_events)

    result = asyncio.run(rpc.incoming(recipient, "currency", 1, 3))

    assert result["incoming"][0]["amount"] == expected
    assert result["next_offset"] == 4


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (
            {"result": {"code": 1, "codespace": "mempool", "log": "tx already exists in mempool"}},
            "pending",
        ),
        ({"result": {"code": "1"}}, "pending"),
        ({"result": {"code": 0}}, "pending"),
        ({"result": {"code": 1, "log": "invalid nonce"}}, "rejected"),
        (
            {"result": {"code": 1, "codespace": "mempool", "log": "transaction pool is full"}},
            "rejected",
        ),
        ({"error": {"message": "node catching up"}}, "rejected"),
    ],
)
def test_submission_without_receipt_uses_observed_admission(monkeypatch, response, status):
    prepared = transaction.prepare_transaction({"payload": {"nonce": 7}})
    rpc = chain.Rpc("http://localhost")

    async def no_receipt(tx_hash, *args):
        assert tx_hash == prepared.tx_hash
        return None

    async def broadcast(url, tx, *, session):
        assert tx == prepared
        return response

    monkeypatch.setattr(rpc, "lookup", no_receipt)
    monkeypatch.setattr(rpc, "wait", no_receipt)
    monkeypatch.setattr(chain, "broadcast_tx_wait_async", broadcast)

    outcome = asyncio.run(chain.submit_prepared(rpc, prepared, 1))
    assert (outcome.status, outcome.tx_hash) == (status, prepared.tx_hash)
    if status == "rejected":
        assert outcome.message == (
            response.get("result", {}).get("log") or response["error"]["message"]
        )


@pytest.mark.parametrize(
    "failure",
    [
        WalletError("node_not_ready", "The node has not reported a synced chain."),
        RpcError("the node is busy"),
        TransportError("connection lost"),
    ],
)
def test_a_node_that_fails_after_the_broadcast_leaves_the_transfer_pending(monkeypatch, failure):
    prepared = transaction.prepare_transaction({"payload": {"nonce": 7}})
    network = Network(chain_id="local", first_block_hash="A" * 64)
    rpc = chain.Rpc("http://localhost", expected=network)

    async def fail():
        raise failure

    async def nothing(*args):
        return None

    monkeypatch.setattr(rpc, "identity", fail)
    monkeypatch.setattr(rpc, "lookup", nothing)
    monkeypatch.setattr(rpc, "broadcast", nothing)

    outcome = asyncio.run(chain.submit_prepared(rpc, prepared, 1))
    assert (outcome.status, outcome.tx_hash) == ("pending", prepared.tx_hash)


@pytest.mark.parametrize(
    ("height", "code", "status"),
    [(1, 0, "completed"), ("12", 1, "failed"), (str(2**64 - 1), 2**32 - 1, "failed")],
)
def test_confirmed_execution_requires_matching_hash_and_height(height, code, status):
    tx_hash = "C" * 64
    message = "Execution reverted" if code else None
    receipt = TransactionReceipt.from_lookup(
        {
            "result": {"hash": tx_hash, "height": height, "tx_result": {"code": code}},
            "success": code == 0,
            "message": message,
        }
    )
    proof = chain.confirmed_receipt(tx_hash, receipt)
    assert (proof.status, proof.height, proof.message) == (status, int(height), message)
    with pytest.raises(WalletError, match="inconsistent receipt"):
        chain.confirmed_receipt("D" * 64, receipt)


@pytest.mark.parametrize("execution", [None, {}, {"code": 1}])
def test_receipt_requires_execution_evidence_for_success(execution):
    digest = "A" * 64
    receipt = TransactionReceipt.from_lookup(
        {"result": {"hash": digest, "height": 1, "tx_result": execution}, "success": True}
    )
    with pytest.raises(WalletError, match="inconsistent receipt"):
        chain.confirmed_receipt(digest, receipt)


@pytest.mark.parametrize(
    ("height", "code"),
    [
        (True, 0),
        (1.5, 0),
        (None, 0),
        ("0", 0),
        ("+1", 0),
        ("１", 0),
        (2**64, 0),
        (1, False),
        (1, 0.0),
        (1, None),
        (1, -1),
        (1, 2**32),
    ],
)
def test_receipt_rejects_malformed_execution_outcomes(monkeypatch, tmp_path, height, code):
    digest = "A" * 64

    async def lookup(url, tx_hash, **kwargs):
        return {"result": {"hash": tx_hash, "height": height, "tx_result": {"code": code}}}

    monkeypatch.setattr(transaction, "get_tx_async", lookup)
    result = CliRunner().invoke(cli.app, ["--home", str(tmp_path), "--json", "receipt", digest])
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error"]["code"] == "invalid_receipt"


@pytest.mark.parametrize("width", [80, 100])
def test_rich_preview_shows_the_entire_transfer(width):
    timestamp = int(datetime.now(UTC).timestamp())
    plan = Plan(
        network=Network(chain_id="wallet-test", first_block_hash="A" * 64),
        sender="1" * 64,
        recipient="2" * 64,
        amount="1.000000000000000000000000000001",
        nonce=1,
        chi_estimate=500,
        chi_limit=502,
        created_at=timestamp,
        expires_at=timestamp + 300,
    )
    output = StringIO()
    render_preview(Console(file=output, width=width, color_system=None), plan)
    for expected in (plan.sender, plan.recipient, plan.amount, plan.proposal_id, "502 (est. 500)"):
        assert expected in output.getvalue()


def test_json_reports_file_validation_and_rpc_failures(tmp_path, monkeypatch):
    class Unreachable:
        async def balance(self, address):
            raise TransportError("RPC unreachable")

    monkeypatch.setattr(cli, "Rpc", lambda url: Unreachable())
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{}")
    commands = [
        (["preview", str(tmp_path / "missing.json")], "io_error"),
        (["preview", str(invalid)], "invalid_input"),
        (["balance", "1" * 64], "rpc_error"),
    ]
    runner = CliRunner()
    for args, code in commands:
        result = runner.invoke(cli.app, ["--json", *args])
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == code
