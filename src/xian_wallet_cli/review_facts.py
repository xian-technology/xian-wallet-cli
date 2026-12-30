"""What a review shows beyond the proposal, read from the node of whoever approves it."""

import asyncio

from pydantic import TypeAdapter
from xian_py.exception import XianException

from .domain import Contract, Proposal, WalletError
from .registry import REGISTRY, primary_name, read_offer
from .routes import PAIRS, SIDES, is_swap
from .staking import days_text, read_amount, xian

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

ACCOUNT_NAME = "Registered name"
# A name is an extra. Nobody waits for it.
NAME_SECONDS = 3
# What each call does, and whether it costs the price of a name.
NAME_CALLS = {
    "mint_name": ("Register a name", True),
    "renew_name": ("Renew a name", True),
    "set_primary_name": ("Use a name for this account", False),
}
PRICE_UNREADABLE = {
    "Warning": "The wallet couldn't read the price from the network. The registry takes it from "
    "the allowance you gave it."
}


TOKEN_UNREADABLE = (
    "The wallet couldn't read which token this swap buys. Decline it if you don't know that."
)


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


def name_review(plan: Proposal, facts: Facts | None) -> tuple[str, str, list[tuple[str, str]]]:
    title, paid = NAME_CALLS[plan.payload["function"]]
    if plan.payload["function"] == "renew_name" and buys_forever(plan):
        title = "Keep a name forever"
    details = (facts or PRICE_UNREADABLE).items() if paid else []
    return title, str(plan.payload["kwargs"].get("name")), list(details)


def buys_forever(plan: Proposal) -> bool:
    return plan.payload["kwargs"].get("forever") is True


async def read_facts(node_factory, plan: Proposal) -> Facts:
    """Without what the node doesn't answer: the review says that it is missing."""
    facts = {}
    for read in fact_readers(plan):
        try:
            async with asyncio.timeout(NAME_SECONDS if read is account_name else None):
                node = node_factory()
                # Another network can have a payout with the same number.
                if await node.identity() == plan.network:
                    facts |= await read(node, plan)
        except WalletError, XianException, OSError, LookupError, TypeError, ValueError:
            pass
    return facts


def fact_readers(plan: Proposal) -> list:
    call = plan.payload
    if needs_person(plan):
        return [] if payout_number(plan) is None else [read_payout]
    if call["contract"] == REGISTRY and NAME_CALLS.get(call["function"], ("", False))[1]:
        return [price_facts]
    swap = is_swap(call["contract"], call["function"])
    return [
        *([swap_facts] if swap else []),
        *([account_name] if call["kwargs"].get("to") else []),
    ]


async def swap_facts(node, plan: Proposal) -> Facts:
    """A proposal names pools by number. Only the chain knows which token comes out."""
    args = plan.payload["kwargs"]
    tokens = [args["src"]]
    for number in args["path"] if "path" in args else [args["pair"]]:
        sides = [await node.state(PAIRS, "pairs", number, side) for side in SIDES]
        sides.remove(tokens[-1])
        tokens.append(TypeAdapter(Contract).validate_python(sides[0]))
    return {"Token": tokens[-1], "Route": " > ".join(tokens)}


async def read_payout(node, plan: Proposal) -> Facts:
    return payout_facts(await node.state(TREASURY, "payouts", payout_number(plan)))


async def price_facts(node, plan: Proposal) -> Facts:
    offer = await read_offer(node, plan.sender)
    if offer is None:
        return {}
    forever = buys_forever(plan)
    term = "forever" if forever else f"for {days_text(offer.days)}"
    return {"Price": f"{xian(offer.price_for(forever))} {term}"}


async def account_name(node, plan: Proposal) -> Facts:
    name = await primary_name(node, plan.payload["kwargs"]["to"])
    return {ACCOUNT_NAME: name} if name else {}


def facts_now(node_factory, plan: Proposal) -> Facts:
    return asyncio.run(read_facts(node_factory, plan))
