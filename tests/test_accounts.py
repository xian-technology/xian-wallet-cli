import json

from typer.testing import CliRunner
from xian_py.account_master import create_account_master
from xian_py.wallet import Wallet

from xian_wallet_cli.cli import Output, app
from xian_wallet_cli.domain import Network

PHRASE = (
    "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
)


def test_restore_derive_backup_and_list_without_exposing_secrets(tmp_path):
    runner = CliRunner()
    home = tmp_path / "wallet"
    password = tmp_path / "password"
    password.write_text("local test vault password\n")
    password.chmod(0o600)
    seed = tmp_path / "mnemonic"
    seed.write_text(PHRASE)
    seed.chmod(0o600)

    def run(*args, state=home, code=0):
        result = runner.invoke(app, ["--json", "--home", str(state), *map(str, args)])
        assert result.exit_code == code, result.output
        assert PHRASE not in result.output and password.read_text().strip() not in result.output
        return json.loads(result.stdout)

    first = run("account", "restore", "main", "--mnemonic-file", seed, "--password-file", password)
    expected = Wallet.from_mnemonic(PHRASE).public_key
    assert first["data"]["address"] == expected
    derived = run("account", "derive", "main", "savings", "--index", 1, "--password-file", password)
    assert derived["data"]["address"] == Wallet.from_mnemonic(PHRASE, account_index=1).public_key
    assert expected in {a["address"] for a in run("account", "list")["data"]["accounts"]}
    backup = tmp_path / "backup.json"
    run("account", "backup", "main", "--out", backup)
    assert PHRASE not in backup.read_text()
    assert backup.stat().st_mode & 0o777 == 0o600
    recovery = run(
        "account",
        "restore-backup",
        backup,
        "--password-file",
        password,
        state=tmp_path / "restored",
    )
    assert recovery["data"]["address"] == expected
    assert PHRASE.encode() not in (home / "wallet.sqlite3").read_bytes()


def test_receive_checks_account_on_selected_network_before_sharing(monkeypatch):
    chain = Network(chain_id="local", first_block_hash="A" * 64)
    master = create_account_master(chain.chain_id)
    address = master["sender"]

    class Node:
        policy = {"version": 1, "transition_chi": 1000, "enrollment_open": True}
        record = None

        async def identity(self):
            return chain

        async def state(self, contract, variable, *keys):
            assert contract == "_accounts"
            if variable == "policy":
                return self.policy
            assert variable == "records" and keys == (address,)
            return self.record

    node = Node()
    monkeypatch.setattr(Output, "node", lambda self: node)
    runner = CliRunner()
    assert runner.invoke(app, ["account", "watch", "primary", address]).exit_code == 0
    receive = ["--json", "receive", "primary"]
    assert json.loads(runner.invoke(app, receive).stdout)["data"]["address"] == address
    node.policy = {"version": 2, "transition_chi": 1000}
    for args in (receive, ["receive", "primary", "--qr"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 2
        assert address not in result.output
        assert "registered hybrid" in result.output
    node.record = master["record"]
    assert json.loads(runner.invoke(app, receive).stdout)["data"]["address"] == address
    assert json.loads(runner.invoke(app, [*receive, "--qr"]).stdout)["data"]["address"] == address
    assert "█" in runner.invoke(app, ["receive", "primary", "--qr"]).stdout
    assert "█" not in runner.invoke(app, ["receive", "primary"]).stdout
    node.policy = None
    result = runner.invoke(app, receive)
    assert result.exit_code == 2 and "missing_authority" in result.stdout


def test_missing_hybrid_sdk_never_generates_legacy_keys(tmp_path, monkeypatch):
    import sys

    from typer.testing import CliRunner

    from xian_wallet_cli.cli import app

    monkeypatch.setitem(sys.modules, "xian_py.hybrid", None)
    folder = tmp_path / "keys"
    result = CliRunner().invoke(
        app,
        [
            "--json",
            "account",
            "create-hybrid",
            "--chain-id",
            "local",
            "--transition-chi",
            "10",
            "--out",
            str(folder),
        ],
    )
    assert result.exit_code == 2
    assert "hybrid_sdk_required" in result.stdout
    assert not folder.exists()
