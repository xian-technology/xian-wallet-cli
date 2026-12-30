"""Questions to the name registry of a network. An unanswered one is never taken for a no."""

import re
from dataclasses import dataclass

from pydantic import TypeAdapter, ValidationError
from xian_py.exception import XianException

from .domain import Address, WalletError
from .staking import read_amount

REGISTRY = "con_nameservice"


def xian_name(text: str) -> str | None:
    """The stored spelling of a text that can be a name."""
    # Checked before lowercasing: other alphabets have letters that become ASCII ones.
    name = text.strip()
    return name.lower() if re.fullmatch(r"[A-Za-z0-9]{3,32}", name) else None


async def ask_registry(node, function: str, **kwargs):
    try:
        return await node.call(REGISTRY, function, kwargs)
    except XianException:
        if await node.functions(REGISTRY):
            raise
        return None


async def primary_name(node, account: str) -> str | None:
    """The name an account chose to be shown with."""
    name = await ask_registry(node, "primary_name", address=account)
    return name if name is None else xian_name(str(name))


async def resolve_name(node, text: str) -> str | None:
    """The owner of a name, None if nobody has it."""
    name = xian_name(text)
    if name is None:
        raise WalletError("invalid_name", "A name has 3 to 32 characters: a to z and digits.")
    return await ask_registry(node, "resolve", name=name)


async def named_account(node, text: str) -> str:
    owner = await resolve_name(node, text)
    if owner is None:
        raise WalletError("name_not_found", f"Nobody has the name {xian_name(text)}.")
    try:
        return TypeAdapter(Address).validate_python(owner)
    except ValidationError as exc:
        raise WalletError(
            "name_without_account",
            f"The name {xian_name(text)} belongs to a contract, not to an account.",
        ) from exc


@dataclass(frozen=True)
class Offer:
    """What a registration or a renewal costs. Renewing is always possible."""

    open: bool
    price: str
    days: int
    # None where the registry sells names for a period only.
    forever_price: str | None
    # How much the registry may already take from the account.
    approved: str

    def price_for(self, forever: bool) -> str:
        if not forever:
            return self.price
        if self.forever_price is None:
            raise WalletError("not_sold_forever", "This network sells names for a period only.")
        return self.forever_price


async def read_offer(node, account: str) -> Offer | None:
    price = await node.state(REGISTRY, "mint_price")
    if price is None:
        return None
    forever_price = await node.state(REGISTRY, "forever_price")
    return Offer(
        open=await node.state(REGISTRY, "enabled") is True,
        price=read_amount(price),
        days=int(read_amount(await node.state(REGISTRY, "registration_period"))),
        forever_price=None if forever_price is None else read_amount(forever_price),
        approved=read_amount(await node.state("currency", "approvals", account, REGISTRY) or 0),
    )
