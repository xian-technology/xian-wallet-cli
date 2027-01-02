"""Native private wallet commands and local engine boundaries."""

from typer.testing import CliRunner

from xian_wallet_cli.cli import app


def test_shielded_exposes_native_recovery_only():
    help_text = CliRunner().invoke(app, ["shielded", "--help"])
    assert help_text.exit_code == 0, help_text.output
    assert "restore" in help_text.output
    assert "archive" not in help_text.output


def pin_engine(tmp_path, monkeypatch, source, **overrides):
    import hashlib
    import json
    import shutil
    from pathlib import Path

    node = Path(shutil.which("node")).resolve()
    engine = tmp_path / "engine.json"
    data = {
        "node": str(node),
        "node_sha256": hashlib.sha256(node.read_bytes()).hexdigest(),
        "module": source,
        "wasm": "AA==",
        **overrides,
    }
    engine.write_text(json.dumps(data))
    engine.chmod(0o600)
    monkeypatch.setenv("XIAN_MATRICT_ENGINE", str(engine))
    monkeypatch.setenv(
        "XIAN_MATRICT_ENGINE_SHA256", hashlib.sha256(engine.read_bytes()).hexdigest()
    )
    return engine


def test_local_engine_receives_secrets_only_through_stdin(tmp_path, monkeypatch):
    from xian_wallet_cli.matrict import execute

    pin_engine(
        tmp_path,
        monkeypatch,
        """
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const r = JSON.parse(readFileSync(0, "utf8"));
assert.equal(process.argv.length, 2);
assert.equal(process.env.NODE_OPTIONS, undefined);
assert.equal(process.env.WALLET_PASSWORD, undefined);
assert.deepEqual([...readFileSync(process.env.XIAN_MATRICT_WASM)], [0]);
assert.equal(r.version, 1);
assert.equal(r.password, "private test password");
console.log(JSON.stringify({ok:true, balance:"123"}));
""",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("NODE_OPTIONS", "--invalid-option")
    monkeypatch.setenv("WALLET_PASSWORD", "private test password")
    monkeypatch.setenv("XIAN_MATRICT_WASM", "/untrusted")
    result = execute("balance", {}, "private test password", backup={"sealed": "test"})
    assert result["balance"] == "123"


def test_rejects_missing_or_changed_engine_before_start(tmp_path, monkeypatch):
    import subprocess

    import pytest

    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.matrict import execute

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("unexpected launch"))

    def refused():
        with pytest.raises(WalletError) as err:
            execute("balance", {}, "hiddenpassword")
        assert "hiddenpassword" not in str(err.value)

    monkeypatch.delenv("XIAN_MATRICT_ENGINE", raising=False)
    refused()
    package = pin_engine(tmp_path, monkeypatch, "module")
    package.write_text(package.read_text().replace("AA==", "AQ=="))
    refused()
    pin_engine(tmp_path, monkeypatch, "module", node_sha256="0" * 64)
    refused()
    pin_engine(tmp_path, monkeypatch, "module", node="node")
    refused()
    pin_engine(tmp_path, monkeypatch, "module", wasm="AA==!")
    refused()
    pin_engine(tmp_path, monkeypatch, "module")
    monkeypatch.delenv("XIAN_MATRICT_ENGINE_SHA256")
    refused()
    package = pin_engine(tmp_path, monkeypatch, "module")
    package.chmod(0o644)
    refused()
    monkeypatch.setenv("XIAN_MATRICT_ENGINE", "engine.json")
    refused()


def test_only_owner_or_system_controlled_runtimes(tmp_path, monkeypatch):
    import hashlib
    import os
    from types import SimpleNamespace

    import pytest

    from xian_wallet_cli.engine import _check_runtime

    node = tmp_path / "node"
    node.write_bytes(b"test runtime")
    digest = hashlib.sha256(node.read_bytes()).hexdigest()
    info = SimpleNamespace(st_mode=0o100755, st_uid=0)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", lambda fd: info)
        _check_runtime(node, digest)
        info.st_uid = os.geteuid() + 1
        with pytest.raises(ValueError):
            _check_runtime(node, digest)
        info.st_uid = os.geteuid()
        info.st_mode = 0o100775
        with pytest.raises(ValueError):
            _check_runtime(node, digest)


def test_failed_engine_cannot_expose_the_secret_through_stderr(tmp_path, monkeypatch):
    import pytest

    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.matrict import execute

    pin_engine(tmp_path, monkeypatch, "process.stdin.pipe(process.stderr);process.exitCode=1;")
    with pytest.raises(WalletError) as exc:
        execute("create", {}, "private test password")
    assert exc.value.code == "engine_failed"
    assert "private test password" not in str(exc.value)


def test_engine_errors_allow_only_known_user_messages():
    from types import SimpleNamespace

    import pytest

    from xian_wallet_cli import matrict
    from xian_wallet_cli.domain import WalletError

    def rejected(message):
        import json

        return SimpleNamespace(returncode=1, stdout=json.dumps({"ok": False, "error": message}))

    for message, expected in [
        ("wallet password, backup or scope is incorrect", "invalid_backup"),
        ("at least 100 distinct funded ledger notes are required", "pool_too_small"),
        ("one-time invoice has already been used", "used_invoice"),
        ("hiddenpassword", "engine_failed"),
    ]:
        with pytest.raises(WalletError) as exc:
            matrict.engine_reply(rejected(message))
        assert exc.value.code == expected
        assert "hiddenpassword" not in str(exc.value)


def test_reading_and_advancing_an_encrypted_backup_is_serialized(tmp_path):
    import concurrent.futures
    import json
    import os
    import time

    from xian_wallet_cli.matrict import locked_backup, save_backup

    path = tmp_path / "private.json"
    save_backup(path, {"sealed": "initial", "index": 0}, replace=False)

    def advance(i):
        with locked_backup(path) as backup:
            time.sleep(0.01)
            save_backup(path, {**backup, "index": backup["index"] + 1}, replace=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(advance, range(4)))
    assert json.loads(path.read_text())["index"] == 4
    assert os.stat(path).st_mode & 0o077 == 0


def test_large_binary_proposal_roundtrips_only_for_the_native_pool(tmp_path):
    import base64
    import json

    import pytest

    from xian_wallet_cli.domain import WalletError, read_proposal

    binary = base64.b64encode(b"r" * 65_536).decode()
    proposal = {
        "version": "xian-wallet-matrict-v1",
        "pool_id": "be" * 32,
        "sender": "aa" * 32,
        "network": {"chain_id": "disposable", "first_block_hash": "EE" * 32},
        "nonce": 1,
        "chi_estimate": 100,
        "chi_limit": 200,
        "created_at": 1000,
        "expires_at": 1100,
        "contract": "con_native_shielded_pool",
        "function": "pay",
        "kwargs": {"record": binary},
    }
    path = tmp_path / "public.json"
    path.write_text(json.dumps(proposal))
    path.chmod(0o600)
    assert read_proposal(path).payload["kwargs"] == {"record": binary}
    for update in [
        {"contract": "unrelated"},
        {"function": "admin"},
        {"kwargs": {"record": binary + "!"}},
        {"kwargs": {"record": binary, "metadata": "side-effect"}},
    ]:
        path.write_text(json.dumps({**proposal, **update}))
        with pytest.raises((ValueError, WalletError)):
            read_proposal(path)


def test_engine_cannot_change_the_reviewed_withdrawal(monkeypatch):
    import pytest

    from xian_wallet_cli import shielded
    from xian_wallet_cli.domain import NATIVE_POOL, WalletError

    destination = "bc" * 32
    call = {"contract": NATIVE_POOL, "function": "withdraw", "kwargs": {"record": "YQ=="}}
    public = {"amount_atoms": "70", "withdraw_to": destination}
    monkeypatch.setattr(shielded, "inspect_record", lambda *a: public)
    assert shielded.reviewed_kwargs({}, call, "withdraw", "70", destination) == call["kwargs"]
    for change in (
        {"contract": "unrelated"},
        {"function": "pay"},
        {"kwargs": {"record": "YQ==", "extra": "hidden"}},
    ):
        with pytest.raises(WalletError):
            shielded.reviewed_kwargs({}, {**call, **change}, "withdraw", "70", destination)
    with pytest.raises(WalletError):
        shielded.reviewed_kwargs({}, call, "withdraw", "71", destination)
    with pytest.raises(WalletError):
        shielded.reviewed_kwargs({}, call, "withdraw", "70", "be" * 32)


def test_cli_rejects_missing_recipient_before_opening_a_wallet_or_rpc(tmp_path):
    import json

    result = CliRunner().invoke(
        app,
        [
            "--json",
            "shielded",
            "prepare",
            "withdraw",
            str(tmp_path / "missing"),
            "--amount",
            "1",
            "--from",
            "ab" * 32,
            "--out",
            str(tmp_path / "plan"),
            "--yes",
        ],
    )
    assert result.exit_code and json.loads(result.stdout)["error"]["code"] == "recipient_required"
    assert not (tmp_path / "plan").exists()


def test_engine_cannot_persist_plaintext_recovery_data_in_the_backup():
    import pytest

    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.shielded import encrypted_result

    envelope = {"format": "xian-matrict-wallet-v1", "salt": "a", "nonce": "b", "ciphertext": "c"}
    assert encrypted_result({"backup": envelope}) == envelope
    for invalid in (None, {**envelope, "master": "test-secret"}, {**envelope, "ciphertext": ""}):
        with pytest.raises(WalletError) as exc:
            encrypted_result({"backup": invalid})
        assert exc.value.code == "invalid_backup" and "test-secret" not in str(exc.value)


def test_aggregate_balance_can_exceed_one_note_limit():
    import pytest

    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.shielded import private_balance

    amount = str(2 * (2**63 - 1))
    assert private_balance({"balance": amount, "note_count": 2}, 2) == (amount, 2)
    for bad in (
        {"balance": amount, "note_count": 1},
        {"balance": "0", "note_count": 3},
        {"balance": "0", "note_count": True},
        {"balance": "-1", "note_count": 1},
    ):
        with pytest.raises(WalletError):
            private_balance(bad, 2)


def test_public_record_review_checks_the_operation_and_every_public_field(monkeypatch):
    import hashlib

    import pytest

    from xian_wallet_cli import matrict
    from xian_wallet_cli.domain import WalletError

    dest = "ab" * 32
    raw = "YQ=="
    digest = hashlib.sha3_384(b"a").hexdigest()
    decoded = {"record_hash": digest, "operation": "withdraw", "amount": "1", "recipient": dest}
    monkeypatch.setattr(matrict, "execute", lambda *a, **kw: decoded)
    assert matrict.inspect_record({}, "withdraw", raw) == {
        "record_hash": digest,
        "amount_atoms": "1",
        "withdraw_to": dest,
    }
    for key, val in (
        ("operation", "deposit"),
        ("amount", 1),
        ("recipient", ""),
        ("record_hash", "cc" * 48),
    ):
        before = decoded[key]
        decoded[key] = val
        with pytest.raises(WalletError):
            matrict.inspect_record({}, "withdraw", raw)
        decoded[key] = before
