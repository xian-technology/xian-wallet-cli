import asyncio
import base64
import hashlib

import pytest

from xian_wallet_cli import pool_fee
from xian_wallet_cli.domain import NATIVE_POOL, Network, WalletError


class Node:
    single = True
    rate = 500
    sent = None

    async def identity(self):
        return Network(chain_id="local", first_block_hash="CD" * 32)

    async def fee_policy(self):
        return {"tx_fee_mode": "paid_metered", "max_tx_chi": 200000, "max_block_chi": 3000000}

    async def state(self, *keys):
        if keys == (NATIVE_POOL, "private_fees_v1"):
            return True
        if keys == (NATIVE_POOL, "single_proof_fees_v2"):
            return self.single
        assert keys == ("chi_cost", "S", "value")
        return self.rate

    async def broadcast_private(self, raw, tx_hash):
        self.sent = raw
        assert hashlib.sha256(raw).hexdigest().upper() == tx_hash


@pytest.mark.parametrize("enabled", [True, False, None])
def test_quote_requests_do_not_disclose_the_fee_mode(enabled):
    class Observed(Node):
        async def state(self, *keys):
            requests.append(keys)
            return await super().state(*keys)

    node = Observed()
    node.single = enabled
    network = asyncio.run(node.identity())
    for mode in ("transfer", "single", "withdraw"):
        requests = []
        if mode == "single" and enabled is not True:
            with pytest.raises(WalletError, match="Single-proof fees are disabled"):
                asyncio.run(pool_fee.price(node, network, mode))
        else:
            asyncio.run(pool_fee.price(node, network, mode))
        assert requests == [
            (NATIVE_POOL, "private_fees_v1"),
            (NATIVE_POOL, "single_proof_fees_v2"),
            ("chi_cost", "S", "value"),
        ]


def test_prices():
    node = Node()
    network = asyncio.run(node.identity())
    assert asyncio.run(pool_fee.price(node, network, "transfer"))["approvedAtoms"] == "18000000000"
    assert asyncio.run(pool_fee.price(node, network, "withdraw"))["approvedAtoms"] == "9000000000"
    assert asyncio.run(pool_fee.price(node, network, "single"))["approvedAtoms"] == "9000000000"
    node.single = False
    with pytest.raises(WalletError):
        asyncio.run(pool_fee.price(node, network, "single"))
    node.rate = 1
    assert (
        asyncio.run(pool_fee.price(node, network, "withdraw"))["approvedAtoms"] == "4500000000000"
    )
    for rate in [False, 0, 7, 500.0]:
        node.rate = rate
        with pytest.raises(WalletError):
            asyncio.run(pool_fee.price(node, network, "withdraw"))


def test_checked_frame():
    value = bytearray(97754)
    value[:4] = b"XPF1"
    value[4:12] = (42).to_bytes(8, "little")
    value[12:17] = b"XMP1\x03"
    at = 12 + 86719
    value[at : at + 32] = bytes.fromhex("ab" * 32)
    value[at + 32 : at + 40] = (52).to_bytes(8, "little")

    def check():
        reply = {
            "privateFrame": base64.b64encode(value).decode(),
            "privateFrameHash": hashlib.sha256(value).hexdigest().upper(),
        }
        return pool_fee.checked_frame(reply, "withdraw", "ab" * 32, "10", "42")

    assert check()[0] == value
    for offset in (0, 4, 12, 16, at, at + 32):
        value[offset] ^= 1
        with pytest.raises(WalletError):
            check()
        value[offset] ^= 1


@pytest.mark.parametrize("single", [False, True])
def test_explicit_self_paid_cli_requires_review_and_preserves_hash(tmp_path, monkeypatch, single):
    import json
    from contextlib import nullcontext

    from typer.testing import CliRunner

    from xian_wallet_cli import cli

    node = Node()
    monkeypatch.setattr(cli.Output, "node", lambda self: node)

    async def history(*_):
        return {"pool_id": "ab" * 32, "pool": NATIVE_POOL, "chain_id": "local"}, {}

    reads = []

    async def checkpoint(*args):
        reads.append("status")
        scope, _ = await history(*args)
        return scope, 1

    async def complete(*args):
        reads.append("all records")
        return await history(*args)

    monkeypatch.setattr(pool_fee, "finalized_checkpoint", checkpoint)
    monkeypatch.setattr(pool_fee, "finalized_history", complete)
    monkeypatch.setattr(pool_fee, "password_for", lambda *a, **kw: "disposable-test")
    wallet = {"ciphertext": "first"}
    monkeypatch.setattr(pool_fee, "locked_backup", lambda _: nullcontext(wallet))
    monkeypatch.setattr(pool_fee, "save_backup", lambda *a, **kw: None)
    price = 90 if single else 180
    raw = bytearray(97253 if single else 194995)
    raw[:12] = (b"XPF2" if single else b"XPF1") + (price * 100_000_000).to_bytes(8, "little")
    raw[12:17] = b"XMP1\x02"
    if not single:
        raw[97253:97258] = b"XMP1\x03"
        raw[184004:184012] = raw[4:12]
    tx_hash = hashlib.sha256(raw).hexdigest().upper()
    calls = []

    def engine(op, scope, password, **kwargs):
        calls.append(op)
        assert kwargs["privateFee"]["approvedAtoms"] == str(price * 100_000_000)
        return dict(
            ok=True,
            privateFrame=base64.b64encode(raw).decode(),
            privateFrameHash=tx_hash,
            backup=dict(format="xian-matrict-wallet-v1", salt="s", nonce="n", ciphertext="secret"),
        )

    monkeypatch.setattr(pool_fee, "execute", engine)
    invoice = tmp_path / "invoice"
    invoice.write_text("xmi1:" + "A" * 12864)
    receipt = tmp_path / "hash"
    args = [
        "--json",
        "--home",
        str(tmp_path / "store"),
        "private",
        "spend",
        str(tmp_path / "wallet"),
        "--invoice",
        str(invoice),
        "--amount",
        "200",
    ]
    if single:
        args.append("--single-proof")
    runner = CliRunner()

    def run(*extra):
        r = runner.invoke(cli.app, [*args, *extra])
        assert "disposable-test" not in r.stdout and "secret" not in r.stdout
        return r

    assert run("--review-only", "--authorize-and-submit").exit_code != 0
    review = run("--review-only")
    assert review.exit_code == 0, review.output
    assert reads == ["status"]
    assert json.loads(review.stdout)["data"]["total_xian"] == str(200 + price)
    assert not calls
    assert run("--fee", str(price), "--receipt", str(receipt)).exit_code != 0
    assert run("--fee", "179", "--receipt", str(receipt), "--authorize-and-submit").exit_code != 0
    assert not calls and not receipt.exists()
    submit = ["--fee", str(price), "--receipt", str(receipt), "--authorize-and-submit"]
    assert run(*submit).exit_code != 0
    approved = json.loads(review.stdout)["data"]["review_id"]
    assert len(approved) == 64
    assert run("--review-only", "--review-id", approved).exit_code != 0
    assert run(*submit, "--review-id", approved, "--fee", "179").exit_code != 0
    assert run(*submit, "--review-id", "0" * 64).exit_code != 0
    submit += ["--review-id", approved]
    original = invoice.read_text()
    invoice.write_text("xmi1:" + "B" * 12864)
    assert run(*submit).exit_code != 0
    invoice.write_text(original)
    wallet["ciphertext"] = "changed"
    assert run(*submit).exit_code != 0
    wallet["ciphertext"] = "first"
    assert not calls and not receipt.exists()
    sent = run(*submit)
    assert sent.exit_code == 0, sent.output
    assert reads[-1] == "all records"
    assert calls == ["private-fee-single" if single else "private-fee-transfer"]
    assert receipt.read_text().strip() == tx_hash and node.sent == raw


def test_review_id_binds_all_approval_fields():
    kwargs = dict(
        mode="single",
        network=asyncio.run(Node().identity()),
        pool_id="ab" * 32,
        target="private invoice",
        atoms="200",
        cost="90",
        backup={"ciphertext": "a"},
    )
    expected = pool_fee.review_id(**kwargs)
    for key, value in {
        "mode": "transfer",
        "target": "other",
        "pool_id": "ba" * 32,
        "network": Network(chain_id="local", first_block_hash="DE" * 32),
        "atoms": "201",
        "cost": "91",
        "backup": {"ciphertext": "b"},
    }.items():
        assert pool_fee.review_id(**{**kwargs, key: value}) != expected


def test_single_frame_rejects_mismatched_review():
    frame = bytearray(97253)
    frame[:12] = b"XPF2" + int(42).to_bytes(8, "little")
    frame[12:17] = b"XMP1\x02"

    def check():
        return pool_fee.checked_frame(
            {
                "privateFrame": base64.b64encode(frame).decode(),
                "privateFrameHash": hashlib.sha256(frame).hexdigest().upper(),
            },
            "single",
            "invoice",
            "10",
            "42",
        )

    assert check()[0] == frame
    for offset in (3, 4, 12, 16):
        frame[offset] ^= 1
        with pytest.raises(WalletError):
            check()
        frame[offset] ^= 1
    frame.append(0)
    with pytest.raises(WalletError):
        check()


def test_single_option_only_works_with_an_invoice(tmp_path):
    with pytest.raises(WalletError, match="requires an invoice"):
        pool_fee._payment_mode(None, "ab" * 32, None, True)
    with pytest.raises(WalletError):
        pool_fee._payment_mode(tmp_path, "ab" * 32, None, True)
    assert pool_fee._payment_mode(None, "ab" * 32, None, False) == ("withdraw", "withdraw")
