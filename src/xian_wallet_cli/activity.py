"""Persistent signing reservations and outgoing transaction receipts."""

import hashlib
import sqlite3
from collections.abc import Callable
from typing import Literal

from pydantic import Field
from xian_py.wallet import Wallet

from .chain import Finality, now
from .domain import (
    LEGACY,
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
    canonical_json,
    check_private_plan_fee,
    native_pool_operation,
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
    # What the call does, so that a repeated one is recognized. Older entries have none.
    purpose: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    height: int | None = None
    chi_used: int | None = None


def activity_key(network: Network, tx_hash: str) -> str:
    return f"{network.chain_id}/{network.first_block_hash}/{tx_hash}"


def nonce_key(plan: Proposal) -> str:
    return activity_key(plan.network, f"{plan.sender}/{plan.nonce}")


def remember_authority(db, network, sender, current):
    key = activity_key(network, sender)
    if prior := known_authority(db, network, sender):
        if current is None:
            raise WalletError(
                "missing_authority", "This wallet already requires hybrid authority for the sender."
            )
        if goes_back(prior, current):
            raise WalletError(
                "stale_authority",
                "The supplied authority conflicts with a newer or different trusted record.",
            )
    if current is not None:
        db.execute(
            "INSERT OR REPLACE INTO records VALUES ('hybrid-authority', ?, ?)",
            (key, current.model_dump_json()),
        )


def goes_back(prior: AccountAuthority, current: AccountAuthority) -> bool:
    """Whether an answer about the keys of an account is older than what is known, or differs."""
    if current.policy["version"] < prior.policy["version"]:
        return True
    if prior.record is None:
        return False
    if current.record is None or current.record["epoch"] < prior.record["epoch"]:
        return True
    return current.record["epoch"] == prior.record["epoch"] and current.record != prior.record


def known_authority(db, network: Network, sender: str) -> AccountAuthority | None:
    row = db.execute(
        "SELECT data FROM records WHERE namespace='hybrid-authority' AND name=?",
        (activity_key(network, sender),),
    ).fetchone()
    return AccountAuthority.model_validate_json(row[0]) if row else None


def trusted_authority(db, plan: Proposal, wallet, answer) -> AccountAuthority | None:
    """The keys that count for this signature: the latest answer, unless it goes back."""
    if answer is None and not isinstance(wallet, Wallet):
        # Nobody answered. What this wallet saw last is the best there is.
        return known_authority(db, plan.network, plan.sender)
    remember_authority(db, plan.network, plan.sender, answer)
    return answer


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
    authority = trusted_authority(db, plan, wallet, authority)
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
            "nonce_already_signed",
            f"This account already signed another transaction for that nonce: {prior.tx_hash}. "
            "Submit that one, or approve this one in its place with "
            f"--replaces {prior.tx_hash}. Only one of the two can go through.",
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
            purpose=purpose(plan.payload),
            private_operation=(
                "allowance"
                if plan.payload["contract"] == "currency"
                and plan.payload["function"] == "approve"
                and plan.payload["kwargs"].get("to") == NATIVE_POOL
                else None
            ),
        )
        with self.store.transaction(write=True) as db:
            if authority is not None or approval.version == LEGACY:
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


def open_activity(store: Store, network: Network, senders: set[str] | None) -> list[Activity]:
    """Transactions without a receipt, the newest first."""
    entries = sorted(
        store.entries("activity", Activity), key=lambda item: item.timestamp, reverse=True
    )
    return [
        row
        for row in entries
        if row.network == network and by_sender(row, senders) and row.status in OPEN
    ]


def by_sender(row: Activity, senders: set[str] | None) -> bool:
    return senders is None or row.sender in senders


async def refresh_activity(node, store: Store, senders: set[str] | None = None) -> None:
    network = await node.identity()
    journal = Journal(store)
    for row in open_activity(store, network, senders)[:50]:
        if result := await node.lookup(row.tx_hash):
            journal.update(network, result)


# They follow the time and the price, so the same swap has others a moment later.
CHANGING = {"deadline", "amountOutMin", "path", "pair"}


def purpose(call: dict) -> str:
    """The same for two calls that do the same thing."""
    kwargs = {name: value for name, value in call["kwargs"].items() if name not in CHANGING}
    if native_pool_operation(call["contract"], call["function"]):
        # Its sealed record never looks the same twice.
        kwargs = {}
    text = canonical_json([call["contract"], call["function"], kwargs])
    return hashlib.sha256(text.encode()).hexdigest().upper()


async def require_unrepeated(node, store: Store, network: Network, call: dict) -> None:
    def same(row: Activity) -> bool:
        return (row.contract, row.function) == (call["contract"], call["function"]) and (
            row.purpose in (None, purpose(call))
        )

    await require_settled(node, store, network, call["sender"], same)


async def require_settled(
    node, store: Store, network: Network, sender: str, same: Callable[[Activity], bool]
) -> None:
    """Never prepare again what an earlier transaction may have done although its answer was lost.

    Whoever repeats a command after a lost answer would pay twice. So the `same` call that turns
    out to be completed stays in the way until its receipt has been looked up."""
    journal = Journal(store)
    for row in open_activity(store, network, {sender}):
        waiting = row.status == "pending" and now() - row.timestamp < PENDING_SECONDS
        if not waiting and not same(row):
            continue
        result = await node.lookup(row.tx_hash)
        if result is None:
            if waiting:
                raise WalletError(
                    "earlier_transaction_open",
                    f"An earlier transaction of this account is not confirmed yet: {row.tx_hash}. "
                    "Submit the same files again or look it up with receipt. If it never arrives, "
                    f"you can go on after {PENDING_SECONDS // 60} minutes.",
                )
        elif result.status != "completed":
            journal.update(network, result)
        elif same(row):
            # Any other completed one stays open too: nobody has been told about it yet.
            raise WalletError(
                "earlier_transaction_completed",
                f"Your earlier transaction {row.tx_hash} has gone through. "
                "Look it up with receipt before you go on, so that you don't do it twice.",
            )
