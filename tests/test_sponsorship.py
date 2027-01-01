"""One private pay can be handed to an independently approving public fee payer."""

import hashlib
import json
from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from xian_wallet_cli import cli, sponsorship
from xian_wallet_cli.domain import Network, PrivatePlan

PAYER = "ba" * 32
NETWORK = Network(chain_id="local", first_block_hash="CD" * 32)
SCOPE = dict(chain_id="local", pool="con_native_shielded_pool", pool_id="ab" * 32)
INVOICE = "xmi1:" + "A" * 12864
BACKUP = dict(format="xian-matrict-wallet-v1", salt="s", nonce="n", ciphertext="secret")
RECORD = "YQ=="


class Node:
    calls = []

    async def identity(self):
        return NETWORK

    async def matrict_page(self, path):
        return {**SCOPE, "enabled": True, "suite": "xian-matrict-n50-v1"}

    async def fee_policy(self):
        return {"tx_fee_mode": "paid_metered", "max_tx_chi": 50000, "max_block_chi": 3000000}

    async def nonce(self, account):
        self.calls.append(account)
        return 2

    async def state(self, *args):
        return 500

    async def balance(self, address):
        self.calls.append(address)
        return "1000"


@pytest.fixture
def pair(tmp_path, monkeypatch):
    node = Node()
    node.calls = []
    calls = []
    monkeypatch.setattr(cli.Output, "node", lambda self: node)

    async def history(*args):
        return SCOPE, dict(height=10, notes=[], spent=[])

    @contextmanager
    def lock(_):
        yield BACKUP

    def execute(op, scope, password=None, **data):
        calls.append((op, data))
        if op == "verify-payment":
            assert password is None and set(data) == {"record", "history"}
            assert data["record"] == RECORD
            return {"operation": "pay", "record_hash": hashlib.sha3_384(b"a").hexdigest()}
        assert op == "transfer" and data["recipient"] == INVOICE
        return {"backup": BACKUP, "transaction": {}}

    monkeypatch.setattr(sponsorship, "finalized_history", history)
    monkeypatch.setattr(sponsorship, "execute", execute)
    monkeypatch.setattr(sponsorship, "locked_backup", lock)
    monkeypatch.setattr(sponsorship, "password_for", lambda *a, **k: "password")
    monkeypatch.setattr(sponsorship, "reviewed_kwargs", lambda *a: {"record": RECORD})

    def persist(_path, envelope, *, replace):
        assert replace and envelope == BACKUP

    monkeypatch.setattr(sponsorship, "save_backup", persist)
    monkeypatch.setattr(
        "xian_wallet_cli.matrict.inspect_record", lambda *a: {"record_hash": "cc" * 48}
    )
    (tmp_path / "invoice").write_text(INVOICE)
    key, request, out = [tmp_path / p for p in ("key", "request", "plan")]

    def run(*args, ok=True):
        result = CliRunner().invoke(
            cli.app, ["--json", "--home", str(tmp_path / "store"), "private", *map(str, args)]
        )
        assert (result.exit_code == 0) == ok, (result.exception, result.output[:200])
        return json.loads(result.stdout)["data" if ok else "error"]

    run("exchange-key", "--out", key)
    create = [
        "request-sponsor",
        tmp_path / "wallet",
        "--amount",
        "0.00000201",
        "--to",
        tmp_path / "invoice",
        "--sponsor",
        PAYER,
        "--out",
        request,
        "--key-file",
        key,
    ]
    accept = ["sponsor", request, "--from", PAYER, "--key-file", key, "--out", out]
    return run, create, accept, node, calls, key, request, out


def test_sponsor_only_prepares_a_fresh_bounded_pay_after_owner_authorization(pair):
    run, create, accept, node, calls, key, request, out = pair
    assert run(*create, ok=False)["code"] == "record_authorization_required"
    assert not calls and not request.exists()
    result = run(*create, "--authorize-record")
    assert node.calls == []
    assert request.stat().st_mode & 0o777 == key.stat().st_mode & 0o777 == 0o600
    decoded = sponsorship.open_request(request, key, result["request_id"])
    assert set(decoded.model_dump()) == {
        "version",
        "network",
        "pool_id",
        "sponsor",
        "chi",
        "not_before",
        "expires_at",
        "record",
    }
    assert decoded.record == RECORD
    assert PAYER not in request.read_text() and INVOICE not in request.read_text()
    assert "record" not in result and "invoice" not in result
    args = accept + ["--request-id", result["request_id"]]
    assert run(*args, "--max-chi", "43799", ok=False)["code"] == "sponsor_fee_limit"
    zero = CliRunner().invoke(
        cli.app, ["private", "sponsor", *map(str, args[1:]), "--max-chi", "0"]
    )
    assert zero.exit_code == 2 and "Invalid value" in zero.output
    assert not out.exists()
    run(*args)
    assert node.calls == [PAYER, PAYER]
    assert [op for op, _ in calls] == ["transfer", "verify-payment"]
    plan = PrivatePlan.model_validate_json(out.read_bytes())
    assert plan.sender == PAYER and plan.function == "pay" and plan.chi_limit == 43800
    assert plan.network == NETWORK and plan.kwargs == {"record": RECORD}
    assert plan.expires_at <= result["expires_at"]


def test_sponsor_rejects_replaced_keys_messages_senders_and_unverified_records(pair, monkeypatch):
    run, create, accept, node, calls, key, request, out = pair
    result = run(*create, "--authorize-record")
    args = accept + ["--request-id", result["request_id"]]
    wrong = args.copy()
    wrong[wrong.index(PAYER)] = "ee" * 32
    run(*wrong, ok=False)
    run(*args[:-1], "a" * 64, ok=False)
    original = key.read_bytes()
    key.write_text("00" * 32 + "\n")
    run(*args, ok=False)
    key.write_bytes(original)
    monkeypatch.setattr(sponsorship, "execute", lambda *a, **kw: {"operation": "deposit"})
    run(*args, ok=False)
    assert not out.exists()
    request.write_text(request.read_text()[:-8])
    run(*args, ok=False)
    assert not out.exists()


def test_expiry_delay_and_network_are_checked_before_sponsor_approval(pair, monkeypatch):
    run, create, accept, node, calls, key, request, out = pair
    result = run(*create, "--authorize-record", "--delay-seconds", "60")
    args = accept + ["--request-id", result["request_id"]]
    assert run(*args, ok=False)["code"] == "sponsor_not_ready"
    monkeypatch.setattr(sponsorship, "now", lambda: result["expires_at"])
    assert run(*args, ok=False)["code"] == "sponsor_expired"
    monkeypatch.setattr(sponsorship, "now", lambda: result["expires_at"] - 100)

    async def other():
        return Network(chain_id="other", first_block_hash=NETWORK.first_block_hash)

    node.identity = other
    assert run(*args, ok=False)["code"] == "network_mismatch"
    assert not out.exists() and not node.calls and len(calls) == 1


def test_confidential_invoice_has_its_own_key_and_keeps_plaintext_local(
    pair, monkeypatch, tmp_path
):
    from xian_wallet_cli import shielded

    run, create, _, _, _, sponsor_key, _, _ = pair
    key, bill = tmp_path / "invoice-key", tmp_path / "bill"
    run("exchange-key", "--out", key)
    monkeypatch.setattr(shielded, "password_for", lambda *a, **k: "password")
    monkeypatch.setattr(shielded, "locked_backup", sponsorship.locked_backup)
    monkeypatch.setattr(shielded, "execute", lambda *a, **k: dict(invoice=INVOICE, backup=BACKUP))
    monkeypatch.setattr(shielded, "save_backup", lambda *a, **k: None)
    result = run("receive", "wallet", "--out", bill, "--invoice-key-file", key)
    assert INVOICE not in bill.read_text() and INVOICE not in json.dumps(result)
    assert result["invoice_fingerprint"] == shielded.invoice_fingerprint(INVOICE)
    create[create.index("--to") + 1] = bill
    run(*create, "--invoice-key-file", sponsor_key, "--authorize-record", ok=False)
    run(*create, "--invoice-key-file", key, "--authorize-record")
    assert shielded.public_invoice(bill, sponsorship.box(key)) == INVOICE
    with pytest.raises(shielded.WalletError):
        shielded.public_invoice(bill, sponsorship.box(sponsor_key))
    bill.write_text(bill.read_text()[:-9])
    with pytest.raises(shielded.WalletError):
        shielded.public_invoice(bill, sponsorship.box(key))


def test_invalid_caps_and_sponsor_verification_fail_closed(pair, monkeypatch):
    run, create, accept, _, _, key, request, out = pair
    result = run(*create, "--authorize-record")
    args = accept + ["--request-id", result["request_id"]]
    monkeypatch.setattr(
        sponsorship, "execute", lambda *a, **kw: {"operation": "pay", "record_hash": "00" * 48}
    )
    assert run(*args, ok=False)["code"] == "invalid_sponsored_payment"
    request.write_text("!" + request.read_text())
    bad_id = sponsorship.identifier(request.read_text().strip())
    assert run(*accept, "--request-id", bad_id, ok=False)["code"] == "invalid_sponsor_request"
    assert not out.exists()


def test_pool_change_or_missing_canonical_input_stops_sponsor(pair, monkeypatch):
    run, create, accept, node, calls, key, request, out = pair
    res = run(*create, "--authorize-record")
    args = accept + ["--request-id", res["request_id"]]

    async def other_pool(*_):
        return {**SCOPE, "pool_id": "dd" * 32}, {}

    monkeypatch.setattr(sponsorship, "finalized_history", other_pool)
    assert run(*args, ok=False)["code"] == "pool_mismatch"
    assert not out.exists() and not node.calls and len(calls) == 1


def test_sponsor_fails_before_decrypting_wallet_without_agreed_recipient(pair):
    run, create, _, _, calls, _, request, _ = pair
    result = run(*create, "--authorize-record", "--invoice-fingerprint", "f" * 64, ok=False)
    assert result["code"] == "invoice_mismatch"
    assert not calls and not request.exists()


def test_invalid_window_or_noncanonical_record_rejected_before_sync(pair):
    run, create, accept, node, calls, key, request, out = pair
    result = run(*create, "--authorize-record")
    original = sponsorship.open_request(request, key, result["request_id"])
    for change in (
        {"expires_at": original.expires_at + 1},
        {"record": "YR=="},
        {"record": "!YQ=="},
    ):
        payload = original.model_copy(update=change)
        text = sponsorship.seal(sponsorship.box(key), payload.model_dump_json().encode())
        request.write_text(text)
        error = run(*accept, "--request-id", sponsorship.identifier(text), ok=False)
        assert error["code"] == "invalid_sponsor_request"
    assert not out.exists() and len(calls) == 1 and not node.calls
