"""Exercise the CLI and installed Xian JS/WASM engine without a funded network."""

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest
from pool_vectors import vectors
from typer.testing import CliRunner

from xian_wallet_cli import cli
from xian_wallet_cli.domain import Network

SCOPE = {
    "suite": "xian-matrict-n50-v1",
    "pool_id": "ab" * 32,
    "chain_id": "wallet-test",
    "app_hash": "fe" * 32,
    "enabled": True,
}
SENDER = "aa" * 32


class FinalizedRecords:
    """Synthetic public deposit history for the SDK interoperability test."""

    def __init__(self):
        self.notes = []

    async def identity(self):
        return Network(chain_id="wallet-test", first_block_hash="A" * 64)

    async def fee_policy(self):
        return {"tx_fee_mode": "paid_metered", "max_tx_chi": 50_000, "max_block_chi": 90_000}

    async def matrict_page(self, path):
        height = 1 + len(self.notes)
        s = {**SCOPE, "height": height, "note_count": len(self.notes), "serial_count": 0}
        root, proofs = vectors(SCOPE["pool_id"], self.notes)
        s["app_hash"] = root
        if path in ("/matrict/status", "/matrict/status/proof=1"):
            return s | {"proofs": proofs[:4]}
        assert path == f"/matrict/notes/start=0/limit={len(self.notes)}/proof=1"
        return {**s, "proofs": proofs[4:], "start": 0, "next": len(self.notes), "notes": self.notes}

    async def matrict_commit(self, height):
        return {
            "header": {
                "chain_id": "wallet-test",
                "height": str(height),
                "app_hash": vectors(SCOPE["pool_id"], self.notes)[0],
            },
            "commit": {"height": str(height), "block_id": {"hash": f"{height:064x}"}},
        }

    async def state(self, *_keys):
        return 500

    async def balance(self, _address):
        return "1000"

    async def nonce(self, sender):
        return 0

    async def estimate(self, call):
        return 100

    def apply_deposit(self, record):
        raw = base64.b64decode(record)
        assert raw[:5] == b"XMP1\x01"
        at = 5
        for idx in range(2):
            note = raw[at : at + 8064]
            at += 8064
            delivery = raw[at : at + 1605]
            at += 1605
            self.notes.append(
                {
                    "index": idx,
                    "note": base64.b64encode(note).decode(),
                    "delivery": base64.b64encode(delivery).decode(),
                    "output_index": idx,
                }
            )


def test_encrypted_backup_receives_after_restore_using_real_local_engine(tmp_path, monkeypatch):
    if "XIAN_MATRICT_ENGINE" not in os.environ:
        root = Path(__file__).resolve().parents[1]
        sdk = root.parent / "xian-js"
        if os.environ.get("XIAN_REQUIRE_MATRICT_ENGINE") == "1":
            pytest.fail("The required pinned MatRiCT+ engine is missing")
        if not (sdk / "packages/client/dist/matrict/index.js").is_file():
            pytest.skip("Requires the installed or built @xian-tech/client MatRiCT+ wallet")
        engine = tmp_path / "engine.json"
        digest = subprocess.check_output(
            ["node", root / "scripts/pack-matrict-engine.mjs", sdk, engine], text=True
        ).strip()
        monkeypatch.setenv("XIAN_MATRICT_ENGINE", str(engine))
        monkeypatch.setenv("XIAN_MATRICT_ENGINE_SHA256", digest)
    node = FinalizedRecords()
    monkeypatch.setattr(cli, "Rpc", lambda url: node)
    runner = CliRunner()
    password = tmp_path / "password"
    password.write_text("disposable private password")
    password.chmod(0o600)

    def run(*args):
        result = runner.invoke(cli.app, ["--json", *[str(x) for x in args]])
        assert result.exit_code == 0, result.output
        assert "disposable private password" not in result.output
        return json.loads(result.stdout)["data"]

    alice, bob, recovered = [tmp_path / name for name in ("alice", "bob", "recovered")]
    for backup in (alice, bob):
        run("shielded", "create", "--out", backup, "--password-file", password)
    # Private receipt needs the pool's scope, never a public account registration.
    private_invoice = tmp_path / "private-invoice"
    issued = run(
        "receive", "--private-wallet", alice, "--out", private_invoice, "--password-file", password
    )
    assert issued["invoice_file"] == str(private_invoice)
    assert private_invoice.read_text().startswith("xmi1:")
    # Restore an untouched encrypted copy, before the payment/invoice exists.
    run("shielded", "restore", bob, "--out", recovered, "--password-file", password)
    invoice = tmp_path / "invoice"
    run("shielded", "invoice", bob, "--out", invoice, "--password-file", password)
    proposal = tmp_path / "proposal"
    report = run(
        "shielded",
        "prepare",
        "deposit",
        alice,
        "--from",
        SENDER,
        "--amount",
        "100000003",
        "--chi-limit",
        "5600",
        "--authorize-record",
        "--to",
        invoice,
        "--out",
        proposal,
        "--password-file",
        password,
        "--yes",
    )
    assert report["amount_atoms"] == "100000003"
    plan = json.loads(proposal.read_text())
    assert plan["version"] == "xian-wallet-matrict-v1" and plan["pool_id"] == SCOPE["pool_id"]
    assert (
        "ciphertext" not in plan["kwargs"]
        and invoice.read_text().strip() not in proposal.read_text()
    )
    node.apply_deposit(plan["kwargs"]["record"])
    balance = run("shielded", "balance", recovered, "--password-file", password)
    assert (balance["balance_atoms"], balance["balance_xian"], balance["note_count"]) == (
        "100000003",
        "1.00000003",
        2,
    )
    assert balance["spendable_xian"] == "1.00000003"
    assert run("shielded", "sync", alice, "--password-file", password)["balance_atoms"] == "0"
