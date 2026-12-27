"""What a review shows beyond the proposal, read from the node of whoever approves it."""

import asyncio

from xian_py.exception import XianException

from .domain import Proposal, WalletError
from .staking import read_amount

type Facts = dict[str, str]

TREASURY = "dao"
UNREADABLE = (
    "The wallet couldn't read this payout from the network, so it can't show the amount and the "
    "recipient. Decline it if you don't know them."
)
PAYOUT_CALLS = {
    "pay": (
        "Pay from the treasury",
        "The treasury of the network pays, not your account. Your account only pays the "
        "network fee.",
    ),
    "cancel_payout": (
        "Cancel a treasury payout",
        "Your vote counts against this payout. It is cancelled once enough validators have done "
        "this, and you can't take it back.",
    ),
}


def needs_person(plan: Proposal) -> bool:
    """Whether the call pays or cancels a payout of the treasury.

    Its arguments say neither the amount nor the recipient, so a person looks at it each time."""
    call = plan.payload
    return call["contract"] == TREASURY and call["function"] in PAYOUT_CALLS


def payout_number(plan: Proposal) -> str | None:
    text = str(plan.payload["kwargs"].get("proposal_id"))
    return text if text.isascii() and text.isdecimal() else None


def payout_review(plan: Proposal, facts: Facts | None) -> tuple[str, str, list[tuple[str, str]]]:
    title, happens = PAYOUT_CALLS[plan.payload["function"]]
    number = payout_number(plan)
    found = (facts or {}).items() or [("Warning", UNREADABLE)]
    return (
        title,
        f"Payout of proposal {number}" if number else "Payout without a valid number",
        [*found, ("What happens", happens)],
    )


def payout_facts(record: dict) -> Facts:
    status, token, to = record["status"], record["contract_name"], record["to"]
    if status not in ("waiting", "paid", "cancelled") or not token:
        raise ValueError
    if not isinstance(token, str) or not isinstance(to, str):
        raise ValueError
    whole, dot, fraction = read_amount(record["amount"]).partition(".")
    amount = f"{int(whole):,}{dot}{fraction}"
    # Anybody can call a token XIAN; only the contract tells which one it is.
    asset = "XIAN" if token == "currency" else f"of the token {token}"
    facts = {"Amount": f"{amount} {asset}", "Recipient": to}
    if status != "waiting":
        facts["Warning"] = f"This payout was already {status}, so this call changes nothing."
    return facts


async def read_facts(node_factory, plan: Proposal) -> Facts:
    """Empty when there is nothing to add or the node gave no answer: the review says which."""
    number = payout_number(plan) if needs_person(plan) else None
    if number is None:
        return {}
    try:
        node = node_factory()
        # Another network can have a payout with the same number.
        if await node.identity() != plan.network:
            return {}
        return payout_facts(await node.state(TREASURY, "payouts", number))
    except WalletError, XianException, OSError, LookupError, TypeError, ValueError:
        return {}


def facts_now(node_factory, plan: Proposal) -> Facts:
    return asyncio.run(read_facts(node_factory, plan))
