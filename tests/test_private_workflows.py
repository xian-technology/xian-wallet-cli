import asyncio
import json

import pytest
from conftest import NOTHING_SENT
from rich.text import Text
from typer.testing import CliRunner

from xian_wallet_cli.cli import app


def run(tmp_path, *args):
    return CliRunner().invoke(app, ["--home", str(tmp_path), "--json", *map(str, args)])


def test_common_paths_offer_private_xian():
    for command, option in (
        ("send", "--private-wallet"),
        ("prepare", "--private-wallet"),
        ("receive", "--private-wallet"),
        ("balance", "--private-wallet"),
        ("account backup", "--private-wallet"),
        ("account restore-backup", "--private-out"),
    ):
        result = CliRunner().invoke(app, [*command.split(), "--help"])
        assert result.exit_code == 0
        assert option in Text.from_ansi(result.stdout).plain


def test_private_send_requires_an_invoice_file_and_native_currency(tmp_path):
    result = run(
        tmp_path,
        "send",
        "--private-wallet",
        tmp_path / "notes",
        "--from",
        "aa" * 32,
        "--to",
        "bb" * 32,
        "--amount",
        "0.00000010",
        "--out",
        tmp_path / "unsigned",
        "--yes",
    )
    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"]["code"] == "invalid_invoice"
    assert not (tmp_path / "unsigned").exists()
    mixed = run(
        tmp_path,
        "prepare",
        "--private-wallet",
        "notes",
        "--from",
        "aa" * 32,
        "--to",
        "invoice",
        "--amount",
        "1",
        "--out",
        "plan",
        "--token",
        "other",
        "--yes",
    )
    assert json.loads(mixed.stdout)["error"]["code"] == "invalid_options"


def test_invoice_file_is_never_an_argv_invoice_or_a_public_receive(tmp_path):
    for arguments in (
        [],
        ["alice", "--out", "invoice"],
        ["--private-wallet", "wallet"],
        ["--private-wallet", "wallet", "--qr", "--out", "invoice"],
        ["alice", "--private-wallet", "wallet", "--out", "invoice"],
    ):
        result = run(tmp_path, "receive", *arguments)
        assert json.loads(result.stdout)["error"]["code"] == "invalid_options"


def test_decimal_amounts_are_exact_and_bounded():
    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.private_cli import atom_amount

    assert atom_amount("0.00000010") == "10"
    assert atom_amount("92233720368.54775807") == str(2**63 - 1)
    for value in ("0", "1e-8", "0.000000001", "92233720368.54775808", "-1", "1."):
        with pytest.raises(WalletError):
            atom_amount(value)


def test_account_private_backup_is_offline_and_never_replaces(tmp_path):
    wallet, copy = tmp_path / "wallet", tmp_path / "copy"
    wallet.write_text(
        json.dumps(
            {
                "format": "xian-matrict-wallet-v1",
                "ciphertext": "sealed",
                "nonce": "nonce",
                "salt": "salt",
            }
        )
    )
    wallet.chmod(0o600)
    result = run(tmp_path, "account", "backup", "--private-wallet", wallet, "--out", copy)
    assert result.exit_code == 0, result.stdout
    assert "sealed" not in result.stdout and json.loads(copy.read_bytes()) == json.loads(
        wallet.read_bytes()
    )
    assert copy.stat().st_mode & 0o077 == 0
    assert (
        run(tmp_path, "account", "backup", "--private-wallet", wallet, "--out", copy).exit_code != 0
    )


def test_dashboard_opens_actionable_private_workflow(tmp_path):
    from textual.widgets import OptionList, TabbedContent

    from xian_wallet_cli.dashboard import WalletApp
    from xian_wallet_cli.state import Store

    async def verify():
        dashboard = WalletApp(Store(tmp_path), lambda: None)
        async with dashboard.run_test(size=(80, 26)) as pilot:
            dashboard.query_one(TabbedContent).active = "private-tab"
            await pilot.pause()
            actions = dashboard.query_one("#private-actions", OptionList)
            actions.focus()
            await pilot.press("enter")
            await pilot.pause()
        assert dashboard.return_value == "status"

    asyncio.run(verify())


def test_invoice_file_matches_shared_full_fingerprint_and_limits(tmp_path):
    import base64

    from xian_wallet_cli.domain import WalletError
    from xian_wallet_cli.shielded import invoice_fingerprint, public_invoice

    value = "xmi1:" + base64.b64encode(bytes(9648)).decode()
    expected = "e5e483fe8df8666a0bf7a19f69275fc1e93b433432c7d9f796d6cfe8834d0692"
    path = tmp_path / "invoice"
    for suffix in ("", "\n", "\r\n"):
        path.write_bytes((value + suffix).encode())
        assert invoice_fingerprint(public_invoice(path)) == expected
    for invalid in (
        value[:-4],
        value + "\n\n",
        value + " ",
        value.replace("A", "_", 1),
        value + "\r",
    ):
        path.write_bytes(invalid.encode())
        with pytest.raises(WalletError) as err:
            public_invoice(path)
        assert err.value.code == "invalid_invoice"
        assert value[:36] not in str(err.value)
    path.write_text(value)
    rejected = run(
        tmp_path,
        "send",
        "--private-wallet",
        "unused",
        "--from",
        "ab" * 32,
        "--amount",
        "1",
        "--to",
        path,
        "--invoice-fingerprint",
        "f" * 64,
        "--out",
        tmp_path / "unused",
    )
    assert json.loads(rejected.stdout)["error"]["code"] == "invoice_mismatch"


def test_public_sender_never_echoes_a_pasted_invoice(tmp_path):
    marker = "xmi1:OWNER-RECEIVING-MATERIAL"
    for args in (
        ["send", "--from", "ab" * 32, "--amount", "1", "--to", marker, "--out", "plan"],
        [
            "private",
            "withdraw",
            "wallet",
            "--from",
            "ab" * 32,
            "--amount",
            "1",
            "--to",
            marker,
            "--out",
            "plan",
        ],
    ):
        result = run(tmp_path, *args)
        assert json.loads(result.stdout)["error"]["code"] == "invoice_requires_private_wallet"
        assert marker not in result.output


def test_private_status_keeps_payer_network_states_and_allowances_separate(tmp_path):
    from xian_wallet_cli.activity import Activity, activity_key
    from xian_wallet_cli.domain import NATIVE_POOL, Network
    from xian_wallet_cli.private_cli import private_activity
    from xian_wallet_cli.state import Store

    store = Store(tmp_path)
    local = Network(chain_id="local", first_block_hash="A" * 64)
    alternate = local.model_copy(update={"first_block_hash": "B" * 64})
    payer = "ab" * 32
    for i, (network, sender, contract, name, status, kind) in enumerate(
        (
            (local, payer, "currency", "approve", "pending", "allowance"),
            (local, payer, NATIVE_POOL, "pay", "approved", None),
            (local, payer, NATIVE_POOL, "withdraw", "failed", None),
            (local, payer, NATIVE_POOL, "deposit", "completed", None),
            (local, payer, NATIVE_POOL, "pay", "rejected", None),
            (local, payer, "currency", "approve", "pending", None),
            (alternate, payer, NATIVE_POOL, "pay", "pending", None),
            (local, "cc" * 32, NATIVE_POOL, "pay", "pending", None),
        )
    ):
        tx_hash = f"{i:064X}"
        store.add(
            "activity",
            activity_key(network, tx_hash),
            Activity(
                network=network,
                sender=sender,
                tx_hash=tx_hash,
                proposal_id="F" * 64,
                contract=contract,
                function=name,
                status=status,
                private_operation=kind,
                timestamp=100 + i,
            ),
        )
    history = private_activity(store, local, payer)
    assert [(row["operation"], row["status"]) for row in history] == [
        ("pay", "rejected"),
        ("deposit", "completed"),
        ("withdraw", "failed"),
        ("pay", "approved"),
        ("allowance", "pending"),
    ]
    assert all(row["public_fee_payer"] == payer for row in history)


def test_submission_interruption_keeps_hash_before_network_io():
    from types import SimpleNamespace

    from xian_py.exception import TransportError

    from xian_wallet_cli.chain import submit_prepared

    tx_hash = "C" * 64
    events = []

    class Interrupted:
        async def lookup(self, digest):
            return None

        async def broadcast(self, tx):
            assert events == [tx_hash]
            raise TimeoutError

        async def wait(self, digest, seconds):
            raise TransportError("temporary loss after broadcast")

    result = asyncio.run(
        submit_prepared(
            Interrupted(), SimpleNamespace(tx_hash=tx_hash), 1, on_broadcast=events.append
        )
    )
    assert result.tx_hash == tx_hash and result.status == "pending"


def test_deposit_selects_only_exact_allowance_and_compares_genesis(tmp_path, monkeypatch):
    from xian_wallet_cli import cli, private_cli
    from xian_wallet_cli.domain import NATIVE_POOL, Network

    expected = Network(chain_id="local", first_block_hash="A" * 64)
    wallet = tmp_path / "wallet"
    wallet.write_text('{"sealed":"fixture"}')
    wallet.chmod(0o600)
    password = tmp_path / "password"
    password.write_text("test-only-password")
    password.chmod(0o600)

    class Node:
        async def fee_policy(self):
            return {"tx_fee_mode": "paid_metered", "max_tx_chi": 50_000, "max_block_chi": 90_000}

        allowance = None
        change = False
        reads = 0

        async def identity(self):
            self.reads += 1
            if self.change and self.reads > 1:
                return expected.model_copy(update={"first_block_hash": "B" * 64})
            return expected

        async def matrict_page(self, path):
            assert path == "/matrict/status"
            return {
                "enabled": True,
                "suite": "xian-matrict-n50-v1",
                "chain_id": "local",
                "pool_id": "bc" * 32,
            }

        async def state(self, *args):
            if args == ("chi_cost", "S", "value"):
                return 500
            assert args == ("currency", "approvals", "ab" * 32, NATIVE_POOL)
            return self.allowance

        async def balance(self, address):
            assert address == "ab" * 32
            return "1000"

        async def nonce(self, sender):
            return 0

        async def estimate(self, payload):
            assert payload["kwargs"] == {"amount": {"__fixed__": "0.1"}, "to": NATIVE_POOL}
            return 400

    node = Node()
    monkeypatch.setattr(cli.Output, "node", lambda self: node)
    monkeypatch.setattr(
        private_cli, "execute", lambda operation, *args, **kwargs: {"ok": operation == "restore"}
    )
    plans = []

    def movement(ctx, action, wallet, sender, atoms, out, *args, **kwargs):
        assert action == "deposit" and kwargs["expected_network"] == expected
        plans.append((atoms, kwargs["password"]))

    monkeypatch.setattr(private_cli.shielded, "prepare_movement", movement)

    def deposit(label, *extra):
        return run(
            tmp_path,
            "private",
            "deposit",
            wallet,
            "--amount",
            "0.1",
            "--from",
            "ab" * 32,
            "--out",
            tmp_path / label,
            "--password-file",
            password,
            *extra,
        )

    for i, grant in enumerate((None, "0.01", "12")):
        node.allowance = grant
        result = deposit(str(i), "--chi-limit", "450")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["operation"] == "allowance" and data["chi_limit"] == 450
    assert not plans
    node.allowance = "0.10000000"
    assert deposit("exact").exit_code == 0 and plans == [("10000000", "test-only-password")]
    node.allowance = "0"
    assert (
        json.loads(deposit("uncapped", "--chi-limit", "399").stdout)["error"]["code"]
        == "chi_limit_too_low"
    )
    assert not (tmp_path / "uncapped").exists()
    node.change = True
    node.reads = 0
    assert json.loads(deposit("fork").stdout)["error"]["code"] == "network_mismatch"
    assert not (tmp_path / "fork").exists()


@pytest.mark.parametrize("operation", ["deposit", "pay", "withdraw"])
def test_native_records_never_reach_remote_simulation(operation):
    from xian_wallet_cli.chain import Rpc
    from xian_wallet_cli.domain import NATIVE_POOL, Network, UnsignedPayload, WalletError
    from xian_wallet_cli.proposals import prepare_call, prepare_payload

    class Node:
        async def fee_policy(self):
            return {"tx_fee_mode": "paid_metered", "max_tx_chi": 50_000, "max_block_chi": 90_000}

        async def identity(self):
            return Network(chain_id="local", first_block_hash="A" * 64)

        async def nonce(self, sender):
            return 0

        async def estimate(self, *args):
            pytest.fail("relayable native record reached the RPC estimator before approval")

    node = Node()

    def prepare(cap, pool):
        return asyncio.run(
            prepare_call(
                node,
                NOTHING_SENT,
                "ab" * 32,
                NATIVE_POOL,
                operation,
                {"record": "YQ=="},
                cap,
                300,
                pool_id=pool,
            )
        )

    with pytest.raises(WalletError) as err:
        prepare(None, "bc" * 32)
    assert err.value.code == "private_fee_cap_required"
    secured = prepare(50000, "bc" * 32)
    assert secured.chi_estimate == 0 and secured.chi_limit == 50000
    with pytest.raises(WalletError) as err:
        prepare(50000, None)
    assert err.value.code == "pool_scope_required"
    payload = UnsignedPayload(
        chain_id="local",
        sender="ab" * 32,
        nonce=0,
        chi_supplied=50000,
        contract=NATIVE_POOL,
        function=operation,
        kwargs={"record": "YQ=="},
    )
    with pytest.raises(WalletError) as err:
        asyncio.run(prepare_payload(node, NOTHING_SENT, payload))
    assert err.value.code == "private_simulation_forbidden"
    with pytest.raises(WalletError) as err:
        asyncio.run(Rpc("http://127.0.0.1:1").call(NATIVE_POOL, operation, payload.kwargs))
    assert err.value.code == "private_simulation_forbidden"


def test_bearer_draft_requires_explicit_owner_authorization_and_hides_record(tmp_path, monkeypatch):
    from xian_wallet_cli import presentation, shielded
    from xian_wallet_cli.chain import now
    from xian_wallet_cli.domain import NATIVE_POOL, CallPlan, Network, PrivatePlan, WalletError
    from xian_wallet_cli.telegram import decision_text

    invoice = tmp_path / "invoice"
    invoice.write_text("xmi1:" + "A" * 12864)
    args = [
        "send",
        "--from",
        "ab" * 32,
        "--amount",
        "0.1",
        "--to",
        invoice,
        "--private-wallet",
        "unused",
        "--chi-limit",
        "44000",
        "--out",
        tmp_path / "plan",
    ]
    res = run(tmp_path, *args, "--yes")
    assert json.loads(res.stdout)["error"]["code"] == "record_authorization_required"
    assert not (tmp_path / "plan").exists()
    monkeypatch.setattr(
        shielded, "execute", lambda *a, **kw: pytest.fail("review created a bearer")
    )

    class Node:
        async def fee_policy(self):
            return {"tx_fee_mode": "paid_metered", "max_tx_chi": 50_000, "max_block_chi": 90_000}

        async def identity(self):
            return Network(chain_id="local", first_block_hash="A" * 64)

        async def state(self, *args):
            return 500

        async def balance(self, address):
            return "1000"

    async def history(*args):
        return {"pool_id": "bc" * 32}, {"height": 10}

    monkeypatch.setattr("xian_wallet_cli.cli.Output.node", lambda self: Node())

    async def checkpoint(*_args):
        return {"pool_id": "bc" * 32}, 10

    monkeypatch.setattr(shielded, "finalized_checkpoint", checkpoint)
    monkeypatch.setattr(shielded, "finalized_history", history)
    review = run(tmp_path, *args, "--review-only")
    assert review.exit_code == 0, review.stdout
    assert json.loads(review.stdout)["data"]["record_created"] is False
    assert not (tmp_path / "plan").exists()
    record = "UmVsYXlhYmxl"
    fields = dict(
        network=Network(chain_id="local", first_block_hash="A" * 64),
        sender="aa" * 32,
        contract=NATIVE_POOL,
        function="pay",
        kwargs={"record": record},
        nonce=0,
        chi_limit=44000,
        chi_estimate=0,
        created_at=now(),
        expires_at=now() + 300,
    )
    plan = PrivatePlan(**fields, pool_id="bc" * 32)
    plan.__dict__["public_record"] = {"record_hash": "cc" * 48}
    assert record not in json.dumps(
        presentation.preview_data(plan)
    ) and record not in decision_text(plan)
    with pytest.raises(WalletError):
        presentation.preview_data(CallPlan(**fields))


def test_remote_signer_never_receives_native_record(tmp_path):
    from xian_wallet_cli.agent_cli import broker_call
    from xian_wallet_cli.domain import NATIVE_POOL, CallPlan, Network, WalletError

    plan = CallPlan(
        network=Network(chain_id="local", first_block_hash="A" * 64),
        sender="aa" * 32,
        contract=NATIVE_POOL,
        function="deposit",
        kwargs={"record": "YQ=="},
        nonce=0,
        chi_limit=5600,
        chi_estimate=0,
        created_at=1,
        expires_at=100,
    )
    with pytest.raises(WalletError) as err:
        asyncio.run(
            broker_call(
                tmp_path / "absent.sock", tmp_path / "absent.token", "POST", "/requests", plan
            )
        )
    assert err.value.code == "private_record_local"


def test_relayable_proposal_requires_owner_only_permissions(tmp_path):
    from xian_wallet_cli.domain import NATIVE_POOL, Network, PrivatePlan, WalletError, read_proposal

    plan = PrivatePlan(
        network=Network(chain_id="local", first_block_hash="A" * 64),
        sender="aa" * 32,
        pool_id="be" * 32,
        contract=NATIVE_POOL,
        function="deposit",
        kwargs={"record": "YQ=="},
        nonce=0,
        chi_limit=5600,
        chi_estimate=0,
        created_at=1,
        expires_at=100,
    )
    path = tmp_path / "plan"
    path.write_text(plan.model_dump_json())
    path.chmod(0o644)
    with pytest.raises(WalletError) as err:
        read_proposal(path)
    assert err.value.code == "unsafe_proposal"
    path.chmod(0o600)
    assert read_proposal(path).proposal_id == plan.proposal_id
