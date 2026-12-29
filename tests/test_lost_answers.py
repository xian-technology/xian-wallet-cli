"""A repeated command after a lost answer: what may have happened never happens twice."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import cli
from xian_wallet_cli.activity import PENDING_SECONDS, Activity
from xian_wallet_cli.chain import Finality
from xian_wallet_cli.domain import NATIVE_POOL, Network, WalletError
from xian_wallet_cli.payments import Offer, payment_answered, sign_offer

ME, BOB, EVE = Wallet("11" * 32), "ab" * 32, "cd" * 32
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
UNKNOWN = object()


class Node:
    """A chain with one account that can lose its answers."""

    def __init__(self):
        self.next, self.receipts, self.answers, self.looked_up = 0, {}, True, []

    async def identity(self):
        return NETWORK

    async def nonce(self, _sender):
        return self.next

    async def estimate(self, _call):
        return 100

    async def fee_policy(self):
        return {"tx_fee_mode": "paid_metered", "max_tx_chi": 900_000, "max_block_chi": 9_000_000}

    client = property(lambda self: self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def get_state(self, contract, variable, *_keys):
        return await self.state(contract, _keys[-1] if variable == "pairs" else variable)

    async def state(self, _contract, variable, *_keys):
        pool = {"token0": "con_gold", "token1": "currency", "pairs_num": 1}
        amounts = dict.fromkeys(("approvals", "reserve0", "reserve1"), ContractingDecimal("1000"))
        return {**pool, **amounts}.get(variable)

    async def call(self, contract, function, args, **_options):
        if contract == "con_nameservice":
            return None
        return 30 if function == "getTradeFeeBps" else [args["amountIn"]["__fixed__"], "20"]

    async def matrict_page(self, _path):
        return {}

    async def lookup(self, tx_hash):
        self.looked_up.append(tx_hash)
        return self.receipts.get(tx_hash) if self.answers else None

    async def wait(self, tx_hash, _seconds):
        return await self.lookup(tx_hash)

    async def broadcast(self, transaction):
        self.receipts[transaction.tx_hash] = Finality(
            tx_hash=transaction.tx_hash, status="completed", height=5
        )
        self.next += 1


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    node, count = Node(), iter(range(100))
    monkeypatch.setattr(cli, "Rpc", lambda _url: node)
    monkeypatch.setattr("xian_wallet_cli.shielded.active_scope", lambda _node: node.identity())
    home = tmp_path / "home"
    key = tmp_path / "key"
    key.write_text("11" * 32)
    key.chmod(0o600)

    def run(*args, code=0):
        result = CliRunner().invoke(cli.app, ["--home", str(home), "--json", *args])
        assert result.exit_code == code, result.output
        answer = json.loads(result.output)
        return answer["error"] if code == 2 else answer["data"]

    def json_file(value):
        path = tmp_path / f"{next(count)}.json"
        path.write_text(json.dumps(value))
        return str(path)

    def prepare(*args, code=0):
        out = tmp_path / f"{next(count)}.plan"
        answer = run(*(arg() if callable(arg) else arg for arg in args), "--out", str(out),
                     code=code)  # fmt: skip
        assert out.exists() is (code == 0)
        return answer if code else out

    def submit(plan, *, lost=False, code=None):
        approval = plan.with_suffix(".signed")
        run("approve", str(plan), "--key-file", str(key), "--yes", "--out", str(approval))
        node.answers = not lost
        code = 3 if lost and code is None else code or 0
        answer = run("submit", str(plan), "--approval", str(approval), "--wait", "0.1", code=code)
        node.answers = True
        return answer["tx_hash"]

    def rows():
        return cli.Store(home).entries("activity", Activity)

    return SimpleNamespace(
        node=node, run=run, prepare=prepare, submit=submit, file=json_file, rows=rows, home=home
    )


def payload(wallet):
    call = {"contract": "con_shop", "function": "buy", "kwargs": {"item": 3}}
    return lambda: wallet.file(
        {**call, "chain_id": "wallet-test", "sender": ME.public_key, "nonce": wallet.node.next,
         "chi_supplied": 200}
    )  # fmt: skip


def command(wallet, name):
    me, bob = ("--from", ME.public_key), ("--to", BOB)
    return {
        "prepare": ("prepare", *me, *bob, "--amount", "5"),
        "send": ("send", "--amount", "5", *me, *bob),
        "token": ("send", "--amount", "5", *me, *bob, "--token", "con_gold"),
        "call": ("prepare-call", *me, "--contract", "con_shop", "--function", "buy", "--args",
                 wallet.file({"item": 3})),
        "payload": ("prepare-payload", payload(wallet)),
        "swap": ("dex", "prepare", "currency", "con_gold", "5", *me, *bob, "--slippage-bps", "50"),
        "allowance": ("dex", "allowance", "con_gold", "5", *me),
        "nft": ("nft", "transfer", "con_art", "7", *me, *bob),
        "pool": ("shielded", "allowance", "--amount", "5", *me),
    }[name]  # fmt: skip


ALL = ["prepare", "send", "token", "call", "payload", "swap", "allowance", "nft", "pool"]


@pytest.mark.parametrize("name", ALL)
def test_no_command_repeats_what_went_through_unseen(wallet, name):
    again = command(wallet, name)
    tx_hash = wallet.submit(wallet.prepare(*again), lost=True)
    # A swap has another deadline and another price a moment later.
    for _ in range(2):
        error = wallet.prepare(*again, code=2)
        assert error["code"] == "earlier_transaction_completed" and tx_hash in error["message"]
    wallet.run("receipt", tx_hash)
    wallet.submit(wallet.prepare(*again))
    # Its answer arrived, so doing it once more is a decision.
    wallet.prepare(*again)


@pytest.mark.parametrize("name", ALL)
def test_no_command_goes_on_while_the_outcome_is_open(wallet, name):
    again = command(wallet, name)
    first = wallet.prepare("send", "--amount", "1", "--from", ME.public_key, "--to", EVE)
    tx_hash = wallet.submit(first, lost=True)
    known = wallet.node.receipts.pop(tx_hash)
    error = wallet.prepare(*again, code=2)
    assert error["code"] == "earlier_transaction_open" and tx_hash in error["message"]
    wallet.node.receipts[tx_hash] = known
    wallet.prepare(*again)


def test_a_payment_that_never_arrives_blocks_for_ten_minutes(wallet, monkeypatch):
    again = command(wallet, "send")
    tx_hash = wallet.submit(wallet.prepare(*again), lost=True)
    wallet.node.receipts.clear()
    later = wallet.rows()[0].timestamp + PENDING_SECONDS
    monkeypatch.setattr("xian_wallet_cli.activity.now", lambda: later - 1)
    assert wallet.prepare(*again, code=2)["code"] == "earlier_transaction_open"
    monkeypatch.setattr("xian_wallet_cli.activity.now", lambda: later)
    wallet.prepare(*again)
    # However late it arrives, it counts.
    wallet.node.receipts[tx_hash] = Finality(tx_hash=tx_hash, status="completed", height=5)
    assert wallet.prepare(*again, code=2)["code"] == "earlier_transaction_completed"


@pytest.mark.parametrize("status", ["failed", "rejected"])
def test_a_payment_that_failed_can_be_repeated(wallet, status):
    again = command(wallet, "send")
    tx_hash = wallet.submit(wallet.prepare(*again), lost=True)
    wallet.node.receipts[tx_hash] = Finality(tx_hash=tx_hash, status=status)
    wallet.prepare(*again)
    assert wallet.rows()[0].status == status


def test_other_payments_go_on_and_never_hide_the_unseen_one(wallet):
    me = ("--from", ME.public_key)
    first = ("send", "--amount", "5", *me, "--to", BOB)
    tx_hash = wallet.submit(wallet.prepare(*first), lost=True)
    for other in (
        ("send", "--amount", "5", *me, "--to", EVE),
        ("send", "--amount", "6", *me, "--to", BOB),
        ("send", "--amount", "5", *me, "--to", BOB, "--token", "con_gold"),
        command(wallet, "swap"),
        command(wallet, "nft"),
    ):
        wallet.submit(wallet.prepare(*other))
    # Preparing the others read its receipt, but nobody was told.
    error = wallet.prepare(*first, code=2)
    assert error["code"] == "earlier_transaction_completed" and tx_hash in error["message"]


def test_several_proposals_on_purpose_stay_possible(wallet):
    again = command(wallet, "send")
    plans = [wallet.prepare(*again) for _ in range(3)]
    wallet.submit(plans[0])
    for _ in range(3):
        wallet.submit(wallet.prepare(*again))
    assert wallet.node.next == 4


def test_another_account_or_network_is_never_in_the_way(wallet):
    again = command(wallet, "send")
    wallet.submit(wallet.prepare(*again), lost=True)
    wallet.prepare("send", "--amount", "5", "--from", EVE, "--to", BOB)


def test_only_looks_up_what_can_matter(wallet):
    me = ("--from", ME.public_key)
    for recipient in (BOB, EVE):
        wallet.submit(wallet.prepare("send", "--amount", "5", *me, "--to", recipient), lost=True)
    old = cli.now() + PENDING_SECONDS
    wallet.node.looked_up.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("xian_wallet_cli.activity.now", lambda: old)
        wallet.prepare("send", "--amount", "7", *me, "--to", BOB)
    assert wallet.node.looked_up == []


def test_a_row_of_an_older_version_counts_for_the_same_function(wallet):
    row = {"contract": "currency", "function": "transfer", "tx_hash": "B" * 64}
    wallet.run("network", "list")
    cli.Store(wallet.home).add(
        "activity",
        f"wallet-test/{'A' * 64}/{'B' * 64}",
        Activity(network=NETWORK, proposal_id="C" * 64, sender=ME.public_key,
                 timestamp=cli.now(), status="pending", **row),
    )  # fmt: skip
    wallet.node.receipts["B" * 64] = Finality(tx_hash="B" * 64, status="completed", height=5)
    assert wallet.prepare(*command(wallet, "send"), code=2)["code"] == (
        "earlier_transaction_completed"
    )
    wallet.prepare(*command(wallet, "nft"))


@pytest.mark.parametrize("function", ["deposit", "pay", "withdraw"])
def test_a_private_movement_counts_whatever_its_sealed_record_says(function):
    from xian_wallet_cli.activity import purpose

    def call(record):
        return {"contract": NATIVE_POOL, "function": function, "kwargs": {"record": record}}

    # Two records of the same payment never look alike.
    assert purpose(call("00")) == purpose(call("ff"))
    assert purpose(call("00")) != purpose({**call("00"), "function": "other"})


def test_the_time_in_a_call_is_not_its_purpose():
    from xian_wallet_cli.activity import purpose

    def swap(**changed):
        args = {"amountIn": 5, "src": "currency", "to": BOB, "path": [1], "amountOutMin": 4,
                "deadline": str(datetime.now(UTC)), **changed}  # fmt: skip
        return purpose({"contract": "con_dex", "function": "swap", "kwargs": args})

    assert swap() == swap(amountOutMin=3, deadline="later", path=[2, 3])
    assert len({swap(), swap(amountIn=6), swap(src="con_gold"), swap(to=EVE)}) == 4


@pytest.fixture(scope="module")
def active_backup():
    from xian_py.account_master import account_backup_from_master, create_account_master

    master = create_account_master("wallet-test", policy_version=2)
    return account_backup_from_master(master, "active")


@pytest.fixture(scope="module")
def payer(active_backup):
    from xian_py.hybrid import HybridWallet

    return HybridWallet(active_backup)


def offer(payer, **changed):
    fields = {
        "network": NETWORK, "url": "http://127.0.0.1:8012/report", "asset": "currency",
        "amount": "0.25", "pay_to": BOB, "settlement": "x402_settlement",
        "sender": payer.public_key, "expires_at": cli.now() + 180, **changed,
    }  # fmt: skip
    return Offer(**fields)


def code_of(call, *args, **options):
    with pytest.raises(WalletError) as error:
        call(*args, **options)
    return error.value.code


def test_a_resource_is_not_paid_twice_after_a_lost_answer(tmp_path, payer):
    store = cli.Store(tmp_path / "wallet")
    first = sign_offer(store, offer(payer), payer, 4)
    # The token has used the permit, but nobody saw the answer of the server.
    again = offer(payer, expires_at=cli.now() + 181, amount="0.3")
    assert code_of(sign_offer, store, again, payer, 5) == "earlier_payment_completed"
    for other in ({"url": "http://127.0.0.1:8012/other"}, {"asset": "con_shop"}):
        sign_offer(store, offer(payer, **other), payer, 5)
    payment_answered(store, first.payment_id)
    sign_offer(store, again, payer, 6)


def test_paying_again_on_purpose_stays_possible(tmp_path, payer):
    store = cli.Store(tmp_path / "wallet")
    for nonce in (4, 5, 6):
        report = offer(payer, expires_at=cli.now() + nonce)
        last = sign_offer(store, report, payer, nonce, again=True)
    # Only the last answer is still missing.
    assert code_of(sign_offer, store, offer(payer), payer, 7) == "earlier_payment_completed"
    payment_answered(store, last.payment_id)
    sign_offer(store, offer(payer), payer, 7)


def test_a_permit_that_ran_out_unused_was_no_payment(tmp_path, payer, monkeypatch):
    store = cli.Store(tmp_path / "wallet")
    report = offer(payer)
    sign_offer(store, report, payer, 4)
    monkeypatch.setattr("xian_wallet_cli.payments.now", lambda: report.expires_at)
    later = {"expires_at": report.expires_at + 180}
    sign_offer(store, offer(payer, url="http://127.0.0.1:8012/other", **later), payer, 4)
    sign_offer(store, offer(payer, **later), payer, 5)


@pytest.mark.parametrize("status", [200, 500])
def test_only_the_paid_resource_settles_a_payment(wallet, payer, monkeypatch, status):
    """The command: a server error says nothing, the resource says everything."""
    from xian_wallet_cli import payments

    async def answer(*_args, **_options):
        return status, {}, b"report"

    async def authority(*_args):
        return SimpleNamespace(record=payer.public_record)

    monkeypatch.setattr(payments, "read_response", answer)
    monkeypatch.setattr(payments, "current_authority", authority)
    store, report = cli.Store(wallet.home), offer(payer)
    proof = sign_offer(store, report, payer, 4)
    files = [wallet.home.parent / name for name in ("offer", "signed", "resource")]
    files[0].write_text(report.model_dump_json())
    files[1].write_text(json.dumps(proof.to_dict()))
    args = ("x402", "submit", str(files[0]), str(files[1]), "--out", str(files[2]))
    error = wallet.run(*args, code=0 if status == 200 else 2)
    later = offer(payer, expires_at=cli.now() + 181)
    if status == 200:
        sign_offer(store, later, payer, 5)
    else:
        assert error["code"] == "payment_unconfirmed"
        assert code_of(sign_offer, store, later, payer, 5) == "earlier_payment_completed"


def test_the_command_pays_again_only_when_told_to(wallet, payer, active_backup, monkeypatch):
    from xian_wallet_cli import payments

    async def nonce(*_args):
        return 5

    async def authority(*_args):
        return SimpleNamespace(record=payer.public_record)

    monkeypatch.setattr(payments, "payment_nonce", nonce)
    monkeypatch.setattr(payments, "current_authority", authority)
    monkeypatch.setattr(payments, "password_for", lambda *_: "")
    monkeypatch.setattr(payments, "credential", lambda *_: active_backup)
    monkeypatch.setattr(payments, "active_signer_for", lambda *_: payer)
    sign_offer(cli.Store(wallet.home), offer(payer), payer, 4)
    args = ("x402", "approve", wallet.file(offer(payer, amount="0.3").model_dump()),
            "--active-backup", "none", "--yes")  # fmt: skip
    assert wallet.prepare(*args, code=2)["code"] == "earlier_payment_completed"
    wallet.prepare(*args, "--again")
