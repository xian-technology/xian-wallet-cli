"""What the private commands say and assume, so that a person can use them without the manual."""

import json
from contextlib import contextmanager
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from xian_wallet_cli import cli, private_cli, shielded
from xian_wallet_cli.domain import Network, PrivatePlan, WalletError
from xian_wallet_cli.matrict import engine_reply

SENDER = "ab" * 32
ENVELOPE = {"format": "xian-matrict-wallet-v1", "salt": "a", "nonce": "b", "ciphertext": "c"}
NETWORK = Network(chain_id="local", first_block_hash="A" * 64)


class Node:
    funds = "1000"
    allowance = None
    rate = 500

    async def identity(self):
        return NETWORK

    async def fee_policy(self):
        return {"tx_fee_mode": "paid_metered", "max_tx_chi": 300_000, "max_block_chi": 500_000}

    async def matrict_page(self, _path):
        return {
            "enabled": True,
            "suite": "xian-matrict-n50-v1",
            "chain_id": "local",
            "pool_id": "bc" * 32,
        }

    async def nonce(self, _sender):
        return 0

    async def estimate(self, _call):
        return 264

    async def balance(self, address):
        assert address == SENDER
        return self.funds

    async def state(self, contract, *keys):
        if contract == "chi_cost":
            assert keys == ("S", "value")
            if self.rate is None:
                raise OSError("no answer")
            return self.rate
        return self.allowance


@pytest.fixture
def private(tmp_path, monkeypatch):
    """The commands with a node, a wallet file and an engine that records what it was asked."""

    class Private:
        node = Node()
        engine = []

        def run(self, *args, as_json=True):
            flags = ["--home", str(tmp_path / "home"), *(["--json"] if as_json else [])]
            return CliRunner().invoke(cli.app, [*flags, "private", *map(str, args)])

        def data(self, *args):
            result = self.run(*args)
            assert result.exit_code == 0, result.output
            return json.loads(result.stdout)["data"]

        def error(self, *args):
            return json.loads(self.run(*args).stdout)["error"]

    case = Private()
    case.engine = []

    async def history(*_args):
        return {"chain_id": "local", "pool_id": "bc" * 32}, {
            "height": 10,
            "block_hash": "cc" * 32,
            "notes": [{}] * 200,
        }

    @contextmanager
    def lock(*_args):
        yield ENVELOPE

    def execute(op, _scope, _password=None, **fields):
        case.engine.append((op, fields))
        return {"ok": True, "backup": ENVELOPE, "transaction": {}}

    async def prepared(_node, _store, sender, contract, function, args, cap, ttl, *, pool_id):
        plan = PrivatePlan(
            network=NETWORK,
            pool_id=pool_id,
            sender=sender,
            contract=contract,
            function=function,
            kwargs=args,
            nonce=0,
            chi_limit=cap,
            chi_estimate=0,
            created_at=1,
            expires_at=1 + ttl,
        )
        plan.__dict__["public_record"] = {"record_hash": "cc" * 48}
        return plan

    monkeypatch.setattr(cli.Output, "node", lambda self: case.node)

    async def checkpoint(*_args):
        return {"pool_id": "bc" * 32}, 10

    monkeypatch.setattr(shielded, "finalized_checkpoint", checkpoint)
    monkeypatch.setattr(shielded, "finalized_history", history)
    monkeypatch.setattr(shielded, "execute", execute)
    monkeypatch.setattr(private_cli, "execute", execute)
    monkeypatch.setattr(shielded, "locked_backup", lock)
    monkeypatch.setattr(private_cli, "locked_backup", lock)
    monkeypatch.setattr(shielded, "save_backup", lambda *a, **k: None)
    monkeypatch.setattr(shielded, "password_for", lambda *a, **k: "fixture password")
    monkeypatch.setattr(private_cli, "password_for", lambda *a, **k: "fixture password")
    monkeypatch.setattr(shielded, "reviewed_kwargs", lambda *a: {"record": "YQ=="})
    monkeypatch.setattr(shielded, "prepare_call", prepared)
    return case


@pytest.mark.parametrize(
    ("engine_text", "code", "said"),
    [
        ("private balance does not cover this amount", "not_enough_private_xian", "Not enough"),
        ("a second private note is required", "one_private_piece", "prepare-spending"),
        ("no two private notes cover this amount", "split_private_balance", "smaller amount"),
        ("wallet password, backup or scope is incorrect", "invalid_backup", "not right"),
        ("one-time invoice has already been used", "used_invoice", "new one"),
    ],
)
def test_engine_refusals_say_what_to_do(engine_text, code, said):
    class Proc:
        returncode = 1
        stdout = json.dumps({"ok": False, "error": engine_text})

    with pytest.raises(WalletError) as err:
        engine_reply(Proc)
    assert err.value.code == code and said in str(err.value)


@pytest.mark.parametrize(
    ("command", "chi"), [("withdraw", 43_800), ("deposit", 5_600), ("prepare-spending", 5_600)]
)
def test_the_usual_fee_limit_needs_no_option(private, tmp_path, command, chi):
    private.node.allowance = "1"
    amount = [] if command == "prepare-spending" else ["--amount", "1"]
    out = tmp_path / "plan"
    options = ["--from", SENDER, "--authorize-record", "--out", out]
    assert private.data(command, "wallet", *amount, *options)["chi_limit"] == chi
    assert json.loads(out.read_text())["chi_limit"] == chi


def test_preparing_for_spending_is_an_empty_deposit_to_oneself(private, tmp_path):
    options = ["--from", SENDER, "--authorize-record", "--out", tmp_path / "plan"]
    private.data("prepare-spending", "wallet", *options)
    [(op, fields)] = private.engine
    assert op == "deposit" and fields["amount"] == "0" and "recipient" not in fields


def test_a_withdrawal_goes_to_the_own_account_unless_told_otherwise(private):
    options = ["--from", SENDER, "--amount", "1", "--review-only"]
    assert private.data("withdraw", "wallet", *options)["destination"] == SENDER
    other = "cd" * 32
    assert private.data("withdraw", "wallet", "--to", other, *options)["destination"] == other


def test_the_review_shows_the_highest_fee_in_xian(private):
    options = ["--from", SENDER, "--amount", "1", "--review-only"]
    assert private.data("withdraw", "wallet", *options)["fee_ceiling"] == "87.6 XIAN (43,800 chi)"
    private.node.rate = None
    assert private.data("withdraw", "wallet", *options)["fee_ceiling"] == "43,800 chi"


@pytest.mark.parametrize(
    ("command", "funds", "message"),
    [
        (
            ["withdraw", "wallet", "--amount", "1"],
            "10.5",
            "Your public account has 10.5 XIAN. The network fee can be up to 87.6 XIAN.",
        ),
        (
            ["deposit", "wallet", "--amount", "20"],
            "20",
            "Your public account has 20 XIAN. You need 20 XIAN, plus up to 11.74 XIAN "
            "for network fees.",
        ),
    ],
)
def test_too_little_public_xian_stops_before_any_proof(private, tmp_path, command, funds, message):
    private.node.funds = funds
    out = tmp_path / "plan"
    error = private.error(*command, "--from", SENDER, "--authorize-record", "--out", out)
    assert error == {"code": "not_enough_public_xian", "message": message}
    assert not out.exists() and all(op == "restore" for op, _ in private.engine)


def test_an_unknown_public_balance_leaves_the_decision_to_the_network(private):
    private.node.rate = None
    private.node.funds = "0"
    private.data("withdraw", "wallet", "--from", SENDER, "--amount", "1", "--review-only")


@pytest.mark.parametrize(
    ("balance", "spendable", "said"),
    [
        ("3050000000", "3050000000", None),
        ("3050000000", "2000000000", "One payment can move up to 20 XIAN."),
        ("3050000000", "0", "prepare-spending"),
        ("0", "0", None),
    ],
)
def test_status_says_how_much_one_payment_can_move(private, monkeypatch, balance, spendable, said):
    reply = {"backup": ENVELOPE, "balance": balance, "spendable": spendable, "note_count": 2}
    monkeypatch.setattr(shielded, "execute", lambda *a, **k: reply)
    text = " ".join(private.run("status", "wallet", as_json=False).output.split())
    if said is None:
        assert "One payment" not in text and "prepare-spending" not in text
    else:
        assert said in text
    whole = Decimal(spendable) / 100_000_000
    assert Decimal(private.data("status", "wallet")["spendable_xian"]) == whole


def test_an_outdated_engine_is_named(private, monkeypatch):
    reply = {"backup": ENVELOPE, "balance": "1", "note_count": 1}
    monkeypatch.setattr(shielded, "execute", lambda *a, **k: reply)
    error = private.error("status", "wallet")
    assert error["code"] == "engine_outdated" and "install-matrict-engine.sh" in error["message"]


def test_created_wallets_are_described_in_words(private, tmp_path):
    text = private.run("create", "--out", tmp_path / "new", as_json=False).output
    assert "{" not in text and "Chain id  local" in text


def test_the_wallet_that_needs_the_password_is_named(private, tmp_path, monkeypatch):
    from xian_wallet_cli import accounts_cli

    asked = []
    monkeypatch.setattr(shielded, "password_for", accounts_cli.password_for)
    monkeypatch.setattr(accounts_cli, "sys", type("Tty", (), {"stdin": Tty(), "stderr": Tty()}))
    monkeypatch.setattr(
        accounts_cli.typer, "prompt", lambda text, **k: asked.append(text) or "fixture password"
    )
    private.run("create", "--out", tmp_path / "new", as_json=False)
    assert asked == ["Private wallet password"]


class Tty:
    def isatty(self):
        return True


@pytest.mark.parametrize(
    ("action", "answers", "expected"),
    [
        ("status", ["w"], ("status", ("w",))),
        ("create", ["new"], ("create", ("new",))),
        ("backup", ["w", "copy"], ("backup", ("w", "copy"))),
        ("restore", ["copy", "w"], ("restore", ("copy", "w"))),
        ("receive", ["w", "inv"], ("invoice", ("w", "inv"))),
        ("revoke", [SENDER, "plan"], ("revoke", (SENDER, "plan"))),
        ("prepare-spending", ["w", SENDER, "plan"], ("prepare_spending", ("w", SENDER, "plan"))),
        ("deposit", ["w", SENDER, "5", "plan"], ("deposit", ("w", SENDER, "5", "plan"))),
        ("send", ["w", SENDER, "5", "inv", "plan"], ("send", ("w", SENDER, "5", "inv", "plan"))),
        (
            "withdraw",
            ["w", SENDER, "5", "", "plan"],
            ("withdraw", ("w", SENDER, "5", SENDER, "plan")),
        ),
    ],
)
def test_the_guided_tasks_ask_only_what_they_need(monkeypatch, action, answers, expected):
    """An empty answer takes what the prompt offers. The fee limit is never asked for."""
    called, replies = [], iter(answers)
    monkeypatch.setattr(
        private_cli.typer,
        "prompt",
        lambda _text, default=None: next(replies) or default,
    )
    for module, names in (
        (
            private_cli,
            ("status", "backup", "revoke", "prepare_spending", "deposit", "send", "withdraw"),
        ),
        (shielded, ("create", "restore", "invoice")),
    ):
        for name in names:
            monkeypatch.setattr(
                module, name, lambda _ctx, *a, name=name: called.append((name, tuple(map(str, a))))
            )
    private_cli.interactive(None, action)
    assert called == [expected] and next(replies, None) is None
