"""Registered names (XSC-006): who they stand for, and getting, renewing and choosing one."""

import asyncio
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer

from .activity import require_unrepeated
from .chain import matching_events, now
from .domain import CallPlan, Document, WalletError
from .files import write_new
from .permissions import units
from .presentation import preview_data, visible
from .profiles import resolve_address
from .proposals import prepare_call
from .registry import REGISTRY, Offer, ask_registry, primary_name, read_offer, resolve_name
from .review_facts import facts_now
from .staking import Funds, date_text, read_funds, read_time

names = typer.Typer(no_args_is_help=True, help="Get a name that others can pay you with.")
Owner = Annotated[str, typer.Option("--from", help="Account that owns the name.")]
Out = Annotated[Path, typer.Option(help="New proposal file.")]
Forever = Annotated[
    bool, typer.Option("--forever", help="Buy the name without an end, not for one period.")
]
Text = Annotated[str, typer.Argument(metavar="NAME")]

type Standing = Literal["free", "own", "taken", "contract", "invalid"]
type Expiry = int | Literal["forever"] | None
type Operation = Literal["register", "renew", "use"]
FUNCTIONS = {"register": "mint_name", "renew": "renew_name", "use": "set_primary_name"}
SOON = 30 * 86_400


class KnownName(Document):
    """A name of this wallet's accounts: a node without an index can't list them."""

    name: str


@dataclass(frozen=True)
class OwnedName:
    name: str
    primary: bool
    # None for a block or two after a registration or renewal.
    expires: Expiry

    @property
    def expires_soon(self) -> bool:
        return isinstance(self.expires, int) and self.expires - now() <= SOON


def remember(store, name: str) -> None:
    try:
        store.add("name", name, KnownName(name=name))
    except WalletError as exc:
        if exc.code != "duplicate_name":
            raise


async def require_offer(node, account: str) -> Offer:
    offer = await read_offer(node, account)
    if offer is None:
        raise WalletError("no_names", "This network has no registry of names.")
    return offer


async def name_standing(node, text: str, account: str | None) -> tuple[Standing, str | None]:
    try:
        owner = await resolve_name(node, text)
    except WalletError as exc:
        if exc.code != "invalid_name":
            raise
        return "invalid", None
    if owner is not None:
        return ("own" if owner == account else "taken"), owner
    return ("contract" if await node.functions(text.strip().lower()) else "free"), None


async def expiry(node, name: str) -> Expiry:
    end = read_time(await ask_registry(node, "expiry_of", name=name))
    if end is None and await node.state(REGISTRY, "permanent", name) is True:
        return "forever"
    return end


async def owned_names(node, store, account: str) -> tuple[list[OwnedName], bool]:
    await require_offer(node, account)
    primary = await primary_name(node, account)
    known = [item.name for item in store.entries("name", KnownName)]
    indexed, complete = await indexed_names(node, account)
    owned = []
    # One after the other, because a node answers only a few such questions at a time.
    for name in sorted({*known, *indexed, *([primary] if primary else [])}):
        if await resolve_name(node, name) == account:
            owned.append(OwnedName(name, name == primary, await expiry(node, name)))
    return owned, complete


async def indexed_names(node, account: str) -> tuple[list[str], bool]:
    found, complete = [], True
    async with node.client as client:
        for event, field in (("NameRegistered", "owner"), ("NameTransferred", "to")):
            events, whole = await matching_events(client, REGISTRY, event, {field: account})
            found += [(item.data_indexed or {}).get("name") for item in events]
            complete = complete and whole
    return [name for name in found if isinstance(name, str)], complete


@names.command()
def show(ctx: typer.Context, account: str) -> None:
    """List the names of an account, how long it has them and which one it is shown with."""
    address = resolve_address(ctx, account)
    owned, complete = asyncio.run(owned_names(ctx.obj.node(), ctx.obj.store, address))
    if ctx.obj.as_json:
        rows = [{**name_data(item), "expires_soon": item.expires_soon} for item in owned]
        ctx.obj.emit({"account": address, "names": rows, "complete": complete})
        return
    lines = [name_line(item) for item in owned] or ["No names yet. Look for one with names find."]
    if not complete:
        lines.append(
            "This node has no complete index, so names may be missing. Look up a name of yours "
            "with names find NAME --from ACCOUNT to add it."
        )
    typer.echo("\n".join(lines))


def name_data(item: OwnedName) -> dict:
    expires = item.expires
    if isinstance(expires, int):
        expires = date_text(expires, "%Y-%m-%dT%H:%M:%SZ")
    return {**asdict(item), "expires": expires}


def name_line(item: OwnedName) -> str:
    notes = ["your primary name"] if item.primary else []
    if item.expires is None:
        notes.append("starts with the next block")
    elif item.expires == "forever":
        notes.append("yours forever")
    else:
        notes.append(f"yours until {date_text(item.expires)}")
    if item.expires_soon:
        notes.append("expires soon: renew it, or others can register it")
    return f"{visible(item.name)}  {' · '.join(notes)}"


@names.command()
def find(
    ctx: typer.Context,
    name: Text,
    account: Annotated[str | None, typer.Option("--from", help="Your account.")] = None,
) -> None:
    """Say whether a name is free, who has it and what it costs."""
    address = resolve_address(ctx, account) if account else None

    async def look():
        node = ctx.obj.node()
        offer = await require_offer(node, address or "0" * 64)
        standing, owner = await name_standing(node, name, address)
        if standing == "own":
            remember(ctx.obj.store, name.strip().lower())
        return offer, standing, owner

    offer, standing, owner = asyncio.run(look())
    ctx.obj.emit(
        {
            "name": name.strip().lower(),
            "standing": standing,
            "account": owner,
            "price": offer.price,
            "days": offer.days,
            "forever_price": offer.forever_price,
            "open": offer.open,
        }
    )


@names.command()
def register(
    ctx: typer.Context, name: Text, sender: Owner, out: Out, forever: Forever = False
) -> None:
    """Prepare the exact allowance for the price, then the registration."""
    save_change(ctx, "register", name, sender, out, forever)


@names.command()
def renew(
    ctx: typer.Context, name: Text, sender: Owner, out: Out, forever: Forever = False
) -> None:
    """Prepare the exact allowance for the price, then one more period or the name forever."""
    save_change(ctx, "renew", name, sender, out, forever)


@names.command()
def use(ctx: typer.Context, name: Text, sender: Owner, out: Out) -> None:
    """Prepare to show the account with one of its names."""
    save_change(ctx, "use", name, sender, out)


def save_change(
    ctx, operation: Operation, text: str, sender: str, out: Path, forever: bool = False
) -> None:
    address = resolve_address(ctx, sender)
    node, store = ctx.obj.node(), ctx.obj.store
    name, offer, plan = asyncio.run(prepare_change(node, store, address, operation, text, forever))
    write_new(out, plan.model_dump_json() + "\n")
    allowing = plan.function == "approve"
    data = {
        "operation": "allow" if allowing else operation,
        "name": name,
        **({} if operation == "use" else paid_terms(offer, forever)),
        "proposal_file": str(out),
        "next": "Approve and submit this proposal."
        + (
            " It lets the registry take exactly the price. After its completed receipt, run the "
            f"same command with a new --out file to {operation} the name."
            if allowing
            else ""
        ),
    }
    if ctx.obj.as_json:
        ctx.obj.emit({**preview_data(plan, facts_now(ctx.obj.node, plan)), **data})
    else:
        ctx.obj.plan(plan)
        typer.echo(data["next"])


def paid_terms(offer: Offer, forever: bool) -> dict:
    return {"price": offer.price_for(forever), "days": None if forever else offer.days}


async def prepare_change(
    node, store, account: str, operation: Operation, text: str, forever: bool = False
) -> tuple[str, Offer, CallPlan]:
    network = await node.identity()
    offer = await require_offer(node, account)
    price = "0" if operation == "use" else offer.price_for(forever)
    standing, _ = await name_standing(node, text, account)
    if standing == "invalid":
        await resolve_name(node, text)
    name = text.strip().lower()
    # Older registries do not know the choice, so only the unusual one is named.
    kwargs = {"name": name, **({"forever": True} if forever else {})}
    call = (REGISTRY, FUNCTIONS[operation], kwargs)
    # Before the allowance: a change that went through has used it up.
    await require_unrepeated(
        node,
        store,
        network,
        {"sender": account, **dict(zip(("contract", "function", "kwargs"), call, strict=True))},
    )
    if operation == "register":
        require_free(name, standing, offer)
        remember(store, name)
    else:
        await require_ready(node, name, standing, account, operation)
    if units(offer.approved) < units(price):
        call = ("currency", "approve", {"amount": {"__fixed__": price}, "to": REGISTRY})
    async with node.client as client:
        funds = await read_funds(client, account)
    require_price(funds, price, 0)
    plan = await prepare_call(node, store, account, *call, None, 300)
    if plan.network != network:
        raise WalletError("network_mismatch", "The network changed during preparation.")
    require_price(funds.quoted(plan._fee_policy), price, plan.chi_limit)
    return name, offer, plan


REFUSALS = {
    "own": ("name_is_yours", "This name is yours already."),
    "taken": ("name_taken", "This name belongs to somebody else."),
    "contract": ("name_of_a_contract", "This is the name of a contract. Nobody can register it."),
}


def require_free(name: str, standing: Standing, offer: Offer) -> None:
    if standing in REFUSALS:
        raise WalletError(*REFUSALS[standing])
    if not offer.open:
        raise WalletError(
            "names_closed",
            f"The name {name} is free, but this network does not register new names now.",
        )


async def require_ready(node, name: str, standing: Standing, account: str, operation) -> None:
    if standing != "own":
        raise WalletError("not_your_name", f"This account does not have the name {name}.")
    end = await expiry(node, name)
    if end == "forever" and operation == "renew":
        raise WalletError("yours_forever", f"The name {name} is yours forever.")
    if end is None:
        raise WalletError(
            "name_starts_soon", "The period of this name starts with the next block. Try again."
        )
    if operation == "use" and await primary_name(node, account) == name:
        raise WalletError("already_primary", f"This account is shown as {name} already.")


def require_price(funds: Funds, price: str, chi: int) -> None:
    if units(funds.balance) < units(price) + funds.fee(chi):
        raise WalletError(
            "not_enough_xian",
            f"This account has {funds.balance} XIAN. That does not cover the price of {price} "
            "XIAN and the network fee.",
        )
