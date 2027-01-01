import asyncio
import base64
import json
from copy import deepcopy
from pathlib import Path

import pytest

from xian_wallet_cli.domain import Network, WalletError

H = "ac" * 32
PATHS = json.loads(Path(__file__).with_name("pool-paths.json").read_text())
ROOT = PATHS["app_hash"]
NET = Network(chain_id="test", first_block_hash="CD" * 32)
STATUS = {
    "suite": "xian-matrict-n50-v1",
    "enabled": True,
    "pool_id": "bb" * 32,
    "chain_id": "test",
    "height": 7,
    "app_hash": ROOT,
    "note_count": 2,
    "serial_count": 1,
}


class Node:
    def __init__(self):
        self.changed = {}
        self.tip_root = ROOT
        self.child_root = ROOT
        self.routes = []

    async def matrict_page(self, path):
        self.routes.append(path)
        head = deepcopy(STATUS)
        if path == "/matrict/status/proof=1":
            return head | {"proofs": PATHS["status"]}
        head["height"] += 1
        head.update(self.changed)
        if "/notes/" in path:
            return {
                "proofs": PATHS["notes"],
                **head,
                "start": 0,
                "next": 2,
                "notes": [
                    {
                        "index": i,
                        "note": base64.b64encode(bytes([i])).decode(),
                        "delivery": "ZQ==",
                        "output_index": i,
                    }
                    for i in range(2)
                ],
            }
        return {"proofs": PATHS["serials"], **head, "start": 0, "next": 1, "serials": ["12" * 32]}

    async def matrict_commit(self, height):
        return {
            "header": {
                "chain_id": "test",
                "height": str(height),
                "app_hash": self.tip_root if height == 7 else self.child_root,
                "last_block_id": {"hash": H.upper()},
            },
            "commit": {
                "height": str(height),
                "block_id": {"hash": H.upper() if height == 7 else "EE" * 32},
            },
        }


def test_sync_reads_all_public_records_from_a_finalized_prefix_and_no_owned_lookup():
    from xian_wallet_cli.matrict_history import finalized_history

    node = Node()
    scope, history = asyncio.run(finalized_history(node, NET))
    assert scope == {"pool": "con_native_shielded_pool", "pool_id": "bb" * 32, "chain_id": "test"}
    assert history == {
        "height": 7,
        "block_hash": H,
        "spent": ["12" * 32],
        "notes": [
            {"note": "AA==", "delivery": {"output_index": 0, "packet": "ZQ=="}},
            {"note": "AQ==", "delivery": {"output_index": 1, "packet": "ZQ=="}},
        ],
    }
    assert node.routes == [
        "/matrict/status/proof=1",
        "/matrict/notes/start=0/limit=2/proof=1",
        "/matrict/serials/start=0/limit=1/proof=1",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"note_count": 1},
        {"pool_id": "aa" * 32},
        {"height": 6},
        {"enabled": False},
        {"proofs": []},
        {"proofs": PATHS["notes"][::-1]},
    ],
)
def test_history_rejects_forks_rollbacks_and_changed_pool_identity(change):
    from xian_wallet_cli.matrict_history import finalized_history

    node = Node()
    node.changed = change
    with pytest.raises(WalletError):
        asyncio.run(finalized_history(node, NET))


def test_mutated_state_requires_the_successor_header():
    from xian_wallet_cli.matrict_history import finalized_history

    node = Node()
    node.tip_root = "00" * 32
    assert asyncio.run(finalized_history(node, NET))[1]["height"] == 7
    node.child_root = "11" * 32
    with pytest.raises(WalletError):
        asyncio.run(finalized_history(node, NET))


def test_pending_successor_is_reported_without_using_an_uncommitted_root(monkeypatch):
    from xian_wallet_cli import matrict_history

    class QuietNode(Node):
        async def matrict_commit(self, height):
            if height == 8:
                return {}
            return await super().matrict_commit(height)

    node = QuietNode()
    node.tip_root = "00" * 32
    clock = iter((10, 31))
    monkeypatch.setattr(matrict_history, "monotonic", lambda: next(clock))
    with pytest.raises(WalletError) as exc:
        asyncio.run(matrict_history.finalized_history(node, NET))
    assert exc.value.code == "pending_checkpoint"


def test_persistent_public_cache_rechecks_proofs_and_skips_unchanged_pages(tmp_path):
    from xian_wallet_cli.matrict_history import finalized_history
    from xian_wallet_cli.state import Store

    store = Store(tmp_path / "home")
    first = asyncio.run(finalized_history(Node(), NET, store))
    node = Node()
    assert asyncio.run(finalized_history(node, NET, store)) == first
    assert node.routes == ["/matrict/status/proof=1"]
    with store.transaction(write=True) as db:
        db.execute(
            "UPDATE records SET data=replace(data, 'AA==', 'BB==') WHERE namespace='pool-pages'"
        )
    with pytest.raises(WalletError, match="proof"):
        asyncio.run(finalized_history(Node(), NET, store))


@pytest.mark.parametrize(
    "bad", [None, "", "AAAA", "A" * 11000, "A" * 10924, "!" * 44, "A" * 42 + "B="]
)
def test_malformed_paths_do_not_replace_a_verified_public_prefix(bad):
    from xian_wallet_cli.matrict_history import finalized_history

    node = Node()
    node.changed = {"proofs": [bad, *PATHS["notes"][1:]]}
    with pytest.raises(WalletError, match="proof"):
        asyncio.run(finalized_history(node, NET))


def test_review_verifies_the_checkpoint_without_reading_notes():
    from xian_wallet_cli.matrict_history import finalized_checkpoint

    node = Node()
    scope, height = asyncio.run(finalized_checkpoint(node, NET))
    assert height == 7 and scope["pool_id"] == STATUS["pool_id"]
    assert node.routes == ["/matrict/status/proof=1"]
