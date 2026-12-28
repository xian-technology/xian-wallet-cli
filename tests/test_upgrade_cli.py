"""The upgrade command around the SDK: what it asks, hands over and says."""

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
from xian_py.upgrade import MASTER, UpgradeError
from xian_py.wallet import Wallet

from xian_wallet_cli import upgrade_cli
from xian_wallet_cli.cli import Output, app
from xian_wallet_cli.domain import Network

OLD = Wallet("11" * 32)
PASSWORD = "a long test password"
PLAN = {
    "address": OLD.public_key,
    "chain_id": "xian-test",
    "balance": "10",
    "cost": "8.192",
    "backup": "keys/master.json",
}


class Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def get_state(self, *_path):
        return True


class Node:
    client = Client()

    async def identity(self):
        return Network(chain_id="xian-test", first_block_hash="A" * 64)


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    calls, status = [], {"value": "completed"}
    monkeypatch.setattr(Output, "node", lambda self: Node())

    async def committed(_node, network, sender):
        return (network, sender)

    monkeypatch.setattr(upgrade_cli, "current_authority", committed)
    monkeypatch.setattr(upgrade_cli, "save_authority", lambda *args: calls.append(args))

    async def fake(client, wallet, folder, password, *, chain_id, confirm, timeout_seconds):
        calls.append((wallet, folder, password, chain_id))
        if status["value"] == "refused":
            raise UpgradeError("not_listed", "This address is not listed.")
        value = status["value"] if confirm(PLAN) else "saved"
        return {"status": value, "address": wallet.public_key, "tx_hash": None}

    monkeypatch.setattr(upgrade_cli, "upgrade_account", fake)
    for name, text in (("key", OLD.private_key), ("password", PASSWORD)):
        path = tmp_path / name
        path.touch(0o600)
        path.write_text(text + "\n")

    def run(*extra, json_mode=True, status_value="completed", stdin=None):
        status["value"] = status_value
        arguments = ["--home", str(tmp_path / "home"), *(["--json"] if json_mode else [])]
        arguments += ["account", "upgrade", "--key-file", str(tmp_path / "key")]
        arguments += ["--password-file", str(tmp_path / "password")]
        arguments += ["--out", str(tmp_path / "keys"), *extra]
        return CliRunner().invoke(app, arguments, input=stdin)

    return SimpleNamespace(run=run, calls=calls, folder=tmp_path / "keys")


def test_a_confirmed_upgrade_uses_the_checked_network_and_saves_the_authority(upgrade):
    result = upgrade.run("--yes", "--address", OLD.public_key)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["status"] == "completed"
    wallet, folder, password, chain_id = upgrade.calls[0]
    assert (wallet.public_key, folder, password) == (OLD.public_key, upgrade.folder, PASSWORD)
    assert chain_id == "xian-test"
    assert len(upgrade.calls) == 2


def test_the_plan_is_shown_and_nothing_is_sent_without_a_yes(upgrade):
    result = upgrade.run("--address", OLD.public_key, json_mode=False, stdin="n\n")
    assert result.exit_code == 4
    assert "8.192 XIAN" in result.output and "second place" in result.output
    assert "same command" in result.output
    assert len(upgrade.calls) == 1


def test_a_program_has_to_confirm_with_an_option(upgrade):
    result = upgrade.run("--address", OLD.public_key)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "confirmation_required"
    assert not upgrade.calls


def test_a_pending_upgrade_has_its_own_exit_code(upgrade):
    result = upgrade.run("--yes", "--address", OLD.public_key, status_value="pending")
    assert result.exit_code == 3 and len(upgrade.calls) == 1


def test_a_refusal_keeps_its_code(upgrade):
    result = upgrade.run("--yes", "--address", OLD.public_key, status_value="refused")
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert error == {"code": "not_listed", "message": "This address is not listed."}


def test_the_key_never_appears_in_the_output(upgrade):
    for status, code in (("completed", 0), ("refused", 2)):
        result = upgrade.run("--yes", status_value=status)
        assert result.exit_code == code and OLD.private_key not in result.output


@pytest.fixture
def typed(tmp_path, monkeypatch):
    """A person at a terminal who types these passwords."""
    monkeypatch.setattr("typer.testing._NamedTextIOWrapper.isatty", lambda _self: True)

    def run(*arguments, passwords):
        answers = "".join(f"{password}\n" for password in passwords)
        home = ["--home", str(tmp_path / "home"), "account"]
        return CliRunner().invoke(app, [*home, *map(str, arguments)], input=answers)

    return run


def test_a_new_password_is_typed_twice_until_the_keys_exist(upgrade, typed, tmp_path):
    """A folder without keys may exist. A typo there would lock the account for good."""
    command = ("upgrade", "--yes", "--key-file", tmp_path / "key", "--out", upgrade.folder)
    upgrade.folder.mkdir()
    result = typed(*command, passwords=[PASSWORD, PASSWORD + "x"])
    assert "do not match" in result.output and not upgrade.calls
    (upgrade.folder / MASTER).touch()
    assert typed(*command, passwords=[PASSWORD]).exit_code == 0


def test_a_new_account_from_a_file_with_another_password_asks_twice(upgrade, typed, tmp_path):
    command = ("add-keys", "saved", "--active-backup", tmp_path / "active.json")
    both = typed(
        *command,
        "--backup-password-file",
        tmp_path / "password",
        passwords=[PASSWORD, PASSWORD + "x"],
    )
    assert "do not match" in both.output
    # One password for both is checked by opening the file.
    one = typed(*command, passwords=[PASSWORD])
    assert "active backup file" in one.output and "match" not in one.output
