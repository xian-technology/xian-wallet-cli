"""Persistent signing reservations and outgoing transaction receipts."""

import sqlite3
from typing import Literal

from pydantic import Field

from .chain import Finality, TransferNetwork, current_authority, now
from .domain import (
    NATIVE_POOL,
    AccountAuthority,
    Address,
    Approval,
    Digest,
    Document,
    Network,
    Proposal,
    WalletError,
    active_signer_for,
    check_private_plan_fee,
    sign_plan,
    verify_approval,
)
from .state import Store


class Activity(Document):
    network: Network
    tx_hash: Digest
    proposal_id: Digest
    sender: Address
    contract: str
    function: str
    timestamp: int
    status: Literal["approved", "completed", "failed", "pending", "rejected"] = "approved"
    private_operation: Literal["allowance"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    height: int | None = None
    chi_used: int | None = None


def activity_key(network: Network, tx_hash: str) -> str:
    return f"{network.chain_id}/{network.first_block_hash}/{tx_hash}"


def nonce_key(plan: Proposal) -> str:
    return activity_key(plan.network, f"{plan.sender}/{plan.nonce}")


def remember_authority(db, network, sender, current):
    key = activity_key(network, sender)
    row = db.execute(
        "SELECT data FROM records WHERE namespace='hybrid-authority' AND name=?", (key,)
    ).fetchone()
    if row:
        prior = AccountAuthority.model_validate_json(row[0])
        if current is None:
            raise WalletError(
                "missing_authority", "This wallet already requires hybrid authority for the sender."
            )
        if (
            current.record["epoch"] < prior.record["epoch"]
            or current.policy["version"] < prior.policy["version"]
            or (current.record["epoch"] == prior.record["epoch"] and current.record != prior.record)
        ):
            raise WalletError(
                "stale_authority",
                "The supplied authority conflicts with a newer or different trusted record.",
            )
    if current is not None:
        db.execute(
            "INSERT OR REPLACE INTO records VALUES ('hybrid-authority', ?, ?)",
            (key, current.model_dump_json()),
        )


async def check_receive_address(store: Store, node: TransferNetwork, address: str) -> None:
    """Require a registered address under strict policy and honor local rollback checks."""
    network = await node.identity()
    authority = await current_authority(node, network, address)
    with store.transaction(write=True) as db:
        remember_authority(db, network, address, authority)


def sign_once(
    db: sqlite3.Connection,
    plan: Proposal,
    wallet,
    *,
    replaces: str | None = None,
    authority=None,
    fee_limit=None,
) -> Approval:
    if wallet.public_key != plan.sender:
        raise WalletError("wrong_signer", "The signing key does not match the sender.")
    remember_authority(db, plan.network, plan.sender, authority)
    row = db.execute(
        "SELECT data FROM records WHERE namespace='signed-nonce' AND name=?", (nonce_key(plan),)
    ).fetchone()
    prior = Approval.model_validate_json(row[0]) if row else None
    if prior and prior.proposal_id == plan.proposal_id:
        plan.require_unexpired(now())
        check_private_plan_fee(plan, fee_limit)
        if authority is not None:
            active_signer_for(plan, wallet, authority)
        verify_approval(plan, prior, authority=authority)
        return prior
    if prior and replaces is None:
        raise WalletError(
            "nonce_already_signed", "This account already signed another proposal for that nonce."
        )
    if replaces is not None and (prior is None or prior.tx_hash != replaces):
        raise WalletError(
            "replacement_mismatch", "The nonce is not reserved by the specified hash."
        )
    signed = sign_plan(plan, wallet, now(), authority=authority, fee_limit=fee_limit)
    db.execute(
        "INSERT OR REPLACE INTO records VALUES ('signed-nonce', ?, ?)",
        (nonce_key(plan), signed.model_dump_json()),
    )
    return signed


def reserve_signing(
    store: Store,
    plan: Proposal,
    wallet,
    *,
    replaces: str | None = None,
    authority=None,
    fee_limit=None,
) -> Approval:
    with store.transaction(write=True) as db:
        return sign_once(
            db, plan, wallet, replaces=replaces, authority=authority, fee_limit=fee_limit
        )


class Journal:
    def __init__(self, store: Store):
        self.store = store

    def record(self, plan: Proposal, approval: Approval, authority=None) -> None:
        entry = Activity(
            network=plan.network,
            tx_hash=approval.tx_hash,
            proposal_id=plan.proposal_id,
            sender=plan.sender,
            contract=plan.payload["contract"],
            function=plan.payload["function"],
            timestamp=now(),
            private_operation=(
                "allowance"
                if plan.payload["contract"] == "currency"
                and plan.payload["function"] == "approve"
                and plan.payload["kwargs"].get("to") == NATIVE_POOL
                else None
            ),
        )
        with self.store.transaction(write=True) as db:
            remember_authority(db, plan.network, plan.sender, authority)
            db.execute(
                "INSERT OR IGNORE INTO records VALUES ('activity', ?, ?)",
                (activity_key(plan.network, approval.tx_hash), entry.model_dump_json()),
            )

    def update(self, network: Network, receipt: Finality) -> None:
        key = activity_key(network, receipt.tx_hash)
        with self.store.transaction(write=True) as db:
            row = db.execute(
                "SELECT data FROM records WHERE namespace='activity' AND name=?", (key,)
            ).fetchone()
            if row is None:
                return
            previous = Activity.model_validate_json(row[0])
            if previous.status in ("completed", "failed"):
                return
            updated = previous.model_copy(update=receipt.model_dump(exclude={"message"}))
            db.execute(
                "UPDATE records SET data=? WHERE namespace='activity' AND name=?",
                (updated.model_dump_json(), key),
            )


OPEN = ("approved", "pending", "rejected")
# Twice as long as nodes keep a transaction waiting, as in the other wallets.
PENDING_SECONDS = 600


def open_activity(store: Store, network: Network, address: str | None) -> list[Activity]:
    """Transactions without a receipt, the newest first."""
    entries = sorted(
        store.entries("activity", Activity), key=lambda item: item.timestamp, reverse=True
    )
    return [
        row
        for row in entries
        if row.network == network and address in (None, row.sender) and row.status in OPEN
    ]


async def refresh_activity(node, store: Store, address: str | None = None) -> None:
    network = await node.identity()
    journal = Journal(store)
    for row in open_activity(store, network, address)[:50]:
        if result := await node.lookup(row.tx_hash):
            journal.update(network, result)


async def require_settled(node, store: Store, network: Network, sender: str, contract: str) -> None:
    """Never prepare again what an earlier transaction may have done although its answer was lost.

    Whoever repeats a command after a lost answer would pay twice. So a call of `contract` that
    turns out to be completed stays in the way until its receipt has been looked up."""
    journal = Journal(store)
    for row in open_activity(store, network, sender)[:50]:
        result = await node.lookup(row.tx_hash)
        if result is not None and result.status == "completed" and row.contract == contract:
            raise WalletError(
                "earlier_transaction_completed",
                f"Your earlier transaction {row.tx_hash} has gone through. "
                "Look it up with receipt before you go on, so that you don't do it twice.",
            )
        if result is not None:
            journal.update(network, result)
        elif row.status == "pending" and now() - row.timestamp < PENDING_SECONDS:
            raise WalletError(
                "earlier_transaction_open",
                f"An earlier transaction of this account is not confirmed yet: {row.tx_hash}. "
                "Submit the same files again or look it up with receipt. If it never arrives, "
                f"you can go on after {PENDING_SECONDS // 60} minutes.",
            )
