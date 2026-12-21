import json
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from xian_wallet_cli.cli import app


def test_native_account_files_preserve_both_roles_and_sign_exact_registration(tmp_path):
    from xian_accounts.hybrid import AccountRecord, account_address, verify
    from xian_py.account_master import account_backup_from_master, import_account_master
    from xian_py.hybrid import decrypt_backup
    from xian_py.transaction import canonical_json

    password = tmp_path / "password"
    password.write_text("")
    password.chmod(0o600)
    folder = tmp_path / "new-account"
    args = [
        "--json",
        "account",
        "create-hybrid",
        "--chain-id",
        "local-test",
        "--transition-chi",
        "1234",
        "--out",
        str(folder),
        "--password-file",
        str(password),
    ]
    assert CliRunner().invoke(app, args).exit_code == 2
    assert not folder.exists()
    password.write_text("a" * 11)
    assert CliRunner().invoke(app, args).exit_code == 2
    assert not folder.exists()
    password.write_text("a" * 12)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    master = import_account_master((folder / "master.json").read_text(), password.read_text())
    active = decrypt_backup((folder / "active.json").read_text(), password.read_text())
    assert active == account_backup_from_master(master, "active")
    record = AccountRecord.from_dict(active["record"])
    sender = account_address(record)
    assert json.loads(result.stdout)["data"]["address"] == sender
    tx = json.loads((folder / "registration.json").read_text())
    assert tx["payload"] == {
        "chain_id": "local-test",
        "contract": "_accounts",
        "function": "create",
        "kwargs": {"record": active["record"]},
        "nonce": 0,
        "sender": sender,
        "chi_supplied": 1234,
    }
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in folder.iterdir())
    assert master["master_seed"] not in result.output
    assert verify(
        record.active,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        role="new_active",
    )
    from xian_wallet_cli import cli
    from xian_wallet_cli.chain import Finality
    from xian_wallet_cli.domain import Network

    captured = []

    class Node:
        async def identity(self):
            return Network(chain_id="local-test", first_block_hash="A" * 64)

        async def lookup(self, tx_hash):
            return None

        async def broadcast(self, transaction):
            captured.append(transaction)

        async def wait(self, tx_hash, seconds):
            return Finality(tx_hash=tx_hash, status="completed", height=1)

    from unittest.mock import patch

    with patch.object(cli.Output, "node", lambda self: Node()):
        submit = [
            "--json",
            "account",
            "register",
            str(folder / "registration.json"),
            "--address",
            sender,
        ]
        assert CliRunner().invoke(app, submit).exit_code == 0
        assert (
            len(captured) == 1
            and captured[0].tx_hash == json.loads(result.stdout)["data"]["tx_hash"]
        )
        tx["metadata"]["auth"]["recovery_proof"] = tx["metadata"]["auth"]["signature"]
        (folder / "registration.json").write_text(json.dumps(tx))
        assert CliRunner().invoke(app, submit).exit_code == 2
        assert len(captured) == 1
    assert CliRunner().invoke(app, args).exit_code != 0


def test_review_uses_separate_committed_authority_and_blocks_legacy_proof(tmp_path, monkeypatch):
    from time import time

    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet, encrypt_backup
    from xian_py.wallet import Wallet

    from xian_wallet_cli import cli
    from xian_wallet_cli.chain import Finality
    from xian_wallet_cli.domain import (
        Approval,
        Network,
        Plan,
        sign_plan,
    )

    chain = Network(chain_id="wallet-test", first_block_hash="A" * 64)
    legacy = Wallet("33" * 32)
    master = create_account_master(
        chain.chain_id, sender=legacy.public_key, epoch=3, policy_version=1
    )
    backup = account_backup_from_master(master, "active")
    policy = {"version": 2, "transition_chi": 1000}
    encrypted = tmp_path / "active.json"
    password = tmp_path / "password"
    password.write_text("owner-only password")
    password.chmod(0o600)
    encrypted.write_text(encrypt_backup(backup, password.read_text()))
    encrypted.chmod(0o600)
    now = int(time())
    plan = Plan(
        network=chain,
        sender=legacy.public_key,
        nonce=2,
        chi_estimate=400,
        chi_limit=500,
        created_at=now,
        expires_at=now + 300,
        amount="1",
        recipient="ef" * 32,
    )
    proposal = tmp_path / "proposal.json"
    proposal.write_text(plan.model_dump_json())
    received = []

    class Node:
        async def identity(self):
            return chain

        async def state(self, contract, variable, *keys):
            assert contract == "_accounts"
            if variable == "policy":
                return policy
            assert variable == "records" and keys == (plan.sender,)
            return self.record

        record = backup["record"]

        async def lookup(self, _hash):
            return None

        async def broadcast(self, prepared):
            received.append(prepared)

        async def wait(self, tx_hash, _seconds):
            return Finality(tx_hash=tx_hash, status="completed", height=1)

    node = Node()
    monkeypatch.setattr(cli.Output, "node", lambda self: node)
    runner = CliRunner()

    def invoke(*args):
        return runner.invoke(app, ["--json", *map(str, args)])

    authority = tmp_path / "authority.json"
    authority_result = invoke("account", "export-authority", plan.sender, "--out", authority)
    assert authority_result.exit_code == 0, authority_result.output
    proof_file = tmp_path / "proof.json"
    args = [
        "approve",
        proposal,
        "--out",
        proof_file,
        "--active-backup",
        encrypted,
        "--authority",
        authority,
        "--password-file",
        password,
        "--yes",
    ]
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    proof = Approval.model_validate_json(proof_file.read_bytes())
    assert proof.version == "xian-wallet-hybrid-approval-v1"
    assert invoke("submit", proposal, "--approval", proof_file).exit_code == 0
    assert received[0].tx_hash == proof.tx_hash
    assert received[0].submitted_bytes.startswith(b"XIAN")
    # Expiry and chain fingerprint are absent from the submitted payload, so the
    # proposal signature must authenticate them separately.
    changed = plan.model_copy(update={"expires_at": plan.expires_at - 1})
    changed_file = tmp_path / "changed.json"
    changed_file.write_text(changed.model_dump_json())
    forged = proof.model_copy(update={"proposal_id": changed.proposal_id})
    forged_file = tmp_path / "forged.json"
    forged_file.write_text(forged.model_dump_json())
    assert invoke("submit", changed_file, "--approval", forged_file).exit_code == 2
    forged = proof.model_copy(update={"transaction_signature": proof.approval_signature})
    forged_file.write_text(forged.model_dump_json())
    assert invoke("submit", proposal, "--approval", forged_file).exit_code == 2
    assert len(received) == 1
    # Approvals have their own signing role: one signed with the transaction
    # role over the proposal digest (the pre-role domain included) is refused.
    signer = HybridWallet(backup)
    digest = bytes.fromhex(proof.proposal_id)
    for signed in (digest, b"XIAN-WALLET-APPROVAL\0v1" + digest):
        transaction_role = signer._sign_payload(signed).hex()
        forged = proof.model_copy(update={"approval_signature": transaction_role})
        forged_file.write_text(forged.model_dump_json())
        assert invoke("submit", proposal, "--approval", forged_file).exit_code == 2
    assert len(received) == 1
    # A different record returned by the trusted node invalidates old signed artifacts.
    node.record = {**backup["record"], "epoch": 4}
    assert invoke("submit", proposal, "--approval", proof_file).exit_code == 2
    assert len(received) == 1
    # Legacy authorization, even under the account's original real Ed key, cannot pass.
    classic = sign_plan(plan, legacy, now)
    proof_file.write_text(classic.model_dump_json())
    assert invoke("submit", proposal, "--approval", proof_file).exit_code == 2
    assert len(received) == 1
    # Offline custody remembers the suite once this signer sees a trusted hybrid record.
    oldkey = tmp_path / "retired.key"
    oldkey.write_text(legacy.private_key)
    oldkey.chmod(0o600)
    next_plan = tmp_path / "next.json"
    next_plan.write_text(plan.model_copy(update={"nonce": 3}).model_dump_json())
    refused = invoke(
        "approve", next_plan, "--key-file", oldkey, "--out", tmp_path / "fallback.json", "--yes"
    )
    assert refused.exit_code == 2
    assert not (tmp_path / "fallback.json").exists()
    # Rebinding an independently acquired public authority file to another network is refused.
    data = json.loads(authority.read_text())
    data["network"]["first_block_hash"] = "B" * 64
    authority.write_text(json.dumps(data))
    proof_file.unlink()
    assert invoke(*args).exit_code == 2
    assert not proof_file.exists()


@pytest.mark.parametrize("operation", ["rotate", "recover"])
def test_hybrid_key_change_and_active_restoration_use_current_roles(
    tmp_path, monkeypatch, operation
):
    from xian_py.account_master import MasterAccountTransitionDraft, import_account_master
    from xian_py.hybrid import decrypt_backup

    from xian_wallet_cli import cli
    from xian_wallet_cli.chain import Finality
    from xian_wallet_cli.domain import AccountAuthority, Network

    password = tmp_path / "password"
    password.write_text("wallet backup password")
    password.chmod(0o600)
    network = Network(chain_id="wallet-test", first_block_hash="A" * 64)
    draft = MasterAccountTransitionDraft.create(network.chain_id)
    sender = draft.active["sender"]
    current = AccountAuthority(
        network=network,
        sender=sender,
        policy={"version": 2, "transition_chi": 1000},
        record=draft.active["record"],
    )
    authority = tmp_path / "authority.json"
    authority.write_text(current.model_dump_json())
    old_master = tmp_path / "offline-master.json"
    old_master.write_text(draft.export_master_backup(password.read_text()))
    old_master.chmod(0o600)

    def invoke(*args):
        return CliRunner().invoke(app, ["--json", *map(str, args)])

    out = tmp_path / "new-keys"
    # A rejected credential must not advance the last trusted epoch.
    bad_authority = tmp_path / "bad-authority.json"
    bad_authority.write_text(
        current.model_copy(
            update={"record": {**current.record, "epoch": current.record["epoch"] + 9}}
        ).model_dump_json()
    )
    rejected = invoke(
        "account",
        "restore-active",
        "--master",
        old_master,
        "--authority",
        bad_authority,
        "--out",
        tmp_path / "bad.json",
        "--password-file",
        password,
    )
    assert rejected.exit_code == 2 and not (tmp_path / "bad.json").exists()
    restore = invoke(
        "account",
        "restore-active",
        "--master",
        old_master,
        "--authority",
        authority,
        "--out",
        tmp_path / "restored.json",
        "--password-file",
        password,
    )
    assert restore.exit_code == 0, restore.output
    assert (
        decrypt_backup((tmp_path / "restored.json").read_text(), password.read_text())
        == draft.active
    )
    kwargs = [
        "account",
        "change-keys",
        operation,
        "--credential",
        old_master,
        "--authority",
        authority,
        "--nonce",
        "4",
        "--out",
        out,
        "--password-file",
        password,
    ]
    with_active = kwargs.copy()
    with_active[with_active.index(old_master)] = tmp_path / "restored.json"
    assert invoke(*with_active).exit_code == 2
    assert not out.exists()
    plaintext = tmp_path / "plaintext.json"
    plaintext.write_text(
        json.dumps(import_account_master(old_master.read_text(), password.read_text()))
    )
    plaintext.chmod(0o600)
    with_plaintext = kwargs.copy()
    with_plaintext[with_plaintext.index(old_master)] = plaintext
    assert invoke(*with_plaintext).exit_code == 2
    assert not out.exists()
    result = invoke(*kwargs)
    assert result.exit_code == 0, result.output
    assert json.loads((out / "master.json").read_text())["kind"] == "xian-account-master-encrypted"
    active = decrypt_backup((out / "active.json").read_text(), password.read_text())
    assert active["sender"] == sender and active["record"]["epoch"] == 1
    tx = json.loads((out / "transition.json").read_bytes())
    assert tx["payload"]["function"] == operation and tx["payload"]["kwargs"] == {
        "record": active["record"]
    }
    received = []

    class Node:
        async def identity(self):
            return network

        async def state(self, contract, var, *args):
            return current.policy if var == "policy" else current.record

        async def lookup(self, tx_hash):
            return None

        async def broadcast(self, prepared):
            received.append(prepared)

        async def wait(self, tx_hash, seconds):
            return Finality(tx_hash=tx_hash, status="completed", height=6)

    monkeypatch.setattr(cli.Output, "node", lambda self: Node())
    args = ["account", "submit-transition", out / "transition.json", "--address", sender]
    assert invoke(*args).exit_code == 0
    assert len(received) == 1
    # The same valid proof must not relay if its signer is only the incumbent active role.
    original = current.record
    swapped = {**original, "active": original["recovery"], "recovery": original["active"]}
    with monkeypatch.context() as patch:
        patch.setattr(Node, "state", AsyncMock(side_effect=[current.policy, swapped]))
        assert invoke(*args).exit_code == 2
        assert len(received) == 1
    tx["metadata"]["auth"]["signature"] = tx["metadata"]["auth"]["active_proof"]
    (out / "transition.json").write_text(json.dumps(tx))
    assert invoke(*args).exit_code == 2
    assert len(received) == 1
