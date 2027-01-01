"""Stake XIAN with validators. Every step produces an unsigned proposal, like all transactions."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated

import typer

from . import staking
from .activity import require_settled
from .chain import now
from .domain import CallPlan, Network, WalletError
from .files import write_new
from .presentation import visible
from .profiles import resolve_address
from .proposals import prepare_call
from .staking import (
    Funds,
    Leaving,
    Overview,
    Position,
    Review,
    Step,
    Validator,
    amount_text,
    leaving_text,
    xian,
)

stakes = typer.Typer(no_args_is_help=True, help="Stake XIAN with validators and get rewards.")
Sender = Annotated[str, typer.Option("--from", help="Account that owns the stake.")]
Out = Annotated[Path, typer.Option(help="New proposal file.")]
Target = Annotated[str, typer.Argument(metavar="VALIDATOR", help="Address, or your contact name.")]

OPERATIONS = {
    "stake": "Stake",
    "take_out": "Take out",
    "collect": "Collect rewards",
    "fetch": "Move to wallet",
}
CHOICE_HELP = (
    "Validators run the network. Each keeps a part of the rewards for itself. Anybody can choose "
    "any name, so compare the address if you look for somebody you know."
)
NO_HISTORY = "This node keeps no history, so it can't tell how much you have received so far."


async def staking_network(node) -> Network:
    network = await node.identity()
    if not await node.has_function(staking.STAKING, "get_validators_page"):
        raise WalletError("no_staking", "This network has no staking that the wallet can use.")
    return network


async def read_stake(node, account: str) -> tuple[Overview, str | None]:
    """The stake of an account, and the rewards it has received so far if the node knows them."""
    await staking_network(node)
    async with node.client as client:
        return (
            await staking.read_overview(client, account),
            await staking.rewards_received(client, account),
        )


async def read_free_stake(node, account: str) -> str:
    try:
        await staking_network(node)
    except WalletError as exc:
        if exc.code == "no_staking":
            return "0"
        raise
    async with node.client as client:
        return await staking.free_stake(client, account, now())


@stakes.command()
def validators(ctx: typer.Context) -> None:
    """List the validators to choose from, those that earn and keep the least first."""

    async def read():
        node = ctx.obj.node()
        await staking_network(node)
        async with node.client as client:
            return staking.by_choice((await staking.read_validators(client)).values())

    found = [item for item in asyncio.run(read()) if item.state != "left"]
    if ctx.obj.as_json:
        ctx.obj.emit({"validators": [item.model_dump() for item in found]})
        return
    typer.echo(CHOICE_HELP)
    for item in found:
        typer.echo("\n" + "\n".join(validator_lines(item)))


def validator_lines(item: Validator) -> list[str]:
    state = "" if item.open else " · takes no new stake now"
    lines = [
        item.title,
        f"  {item.account}",
        f"  {item.status} · keeps {item.fee} % · {xian(item.total.split('.')[0])} staked{state}",
    ]
    return [*lines, f"  {item.note}"] if item.note else lines


@stakes.command()
def show(ctx: typer.Context, account: str) -> None:
    """Show the stake of an account, its rewards and what is on its way out."""
    address = resolve_address(ctx, account)
    overview, received = asyncio.run(read_stake(ctx.obj.node(), address))
    if ctx.obj.as_json:
        ctx.obj.emit({"address": address, **overview_data(overview, received)})
    else:
        typer.echo("\n".join(overview_lines(overview, received)))


def overview_data(overview: Overview, received: str | None) -> dict:
    moment = now()
    return {
        "staked": overview.total("amount"),
        "rewards_to_collect": overview.total("rewards"),
        "rewards_received": received,
        "on_its_way_out": staking.total(entry.amount for entry in overview.leaving),
        "ready_to_fetch": staking.total(entry.amount for entry in ready(overview, moment)),
        **overview.model_dump(include={"positions", "own", "terms"}),
        "leaving": [
            {
                **entry.model_dump(),
                "ready": staking.awaits_payout(entry, moment),
                "status": leaving_text(entry, moment),
            }
            for entry in overview.leaving
        ],
    }


def ready(overview: Overview, moment: int) -> list[Leaving]:
    return [entry for entry in overview.leaving if staking.awaits_payout(entry, moment)]


def overview_lines(overview: Overview, received: str | None) -> list[str]:
    moment = now()
    free = ready(overview, moment)
    waiting = [entry for entry in overview.leaving if entry not in free]
    return [
        f"Staked  {xian(overview.total('amount'))}",
        f"Rewards to collect  {xian(overview.total('rewards'))}",
        f"On its way out  {xian(staking.total(entry.amount for entry in overview.leaving))}",
        f"Rewards received so far  {'unknown' if received is None else xian(received)}",
        *([NO_HISTORY] if received is None else []),
        *section("Ready to move to your wallet", (leaving_line(entry, moment) for entry in free)),
        *section("Your stake", (line for item in overview.positions for line in stake_lines(item))),
        *section("On its way out", (leaving_line(entry, moment) for entry in waiting)),
        *section("Your own validator", own_lines(overview)),
    ]


def section(title: str, lines) -> list[str]:
    found = [f"  {line}" for line in lines]
    return ["", title, *found] if found else []


def leaving_line(entry: Leaving, moment: int) -> str:
    source = "your own stake" if entry.own else entry.validator.title
    return f"{entry.id}  {xian(entry.amount)} from {source}. {leaving_text(entry, moment)}"


def stake_lines(item: Position) -> list[str]:
    return [
        f"{item.validator.title}  {xian(item.amount)} · Rewards {amount_text(item.rewards)}",
        item.validator.account,
        *([item.validator.note] if item.validator.note else []),
        *([f"Rewards go to {item.rewards_to}"] if item.rewards_to else []),
    ]


def own_lines(overview: Overview) -> list[str]:
    if overview.own is None:
        return []
    own = overview.own
    locked = own.bonus != "0" and own.bonus_until is not None
    return [
        f"Own stake  {xian(own.amount)}",
        *(
            [f"Locked part  {xian(own.bonus)} until {staking.date_text(own.bonus_until)}"]
            if locked
            else []
        ),
        f"Stake of everybody  {xian(own.validator.total)}",
        f"State  {own.validator.status}",
        "Its own stake is managed with the validator's tools, not here.",
    ]


@dataclass(frozen=True)
class Choice:
    """What somebody picked in the full-screen wallet. The terminal asks for the rest."""

    account: str
    kind: staking.StepKind
    target: str


def choices(overview: Overview, account: str) -> list[tuple[str, Choice]]:
    """Everything the account can do with stake now, with a label for each."""
    held = {item.validator.account for item in overview.positions}
    options = [
        *(
            (f"Move {xian(entry.amount)} to your wallet", "fetch", str(entry.id))
            for entry in ready(overview, now())
        ),
        *(
            (
                f"Collect rewards from {item.validator.title} · {xian(item.rewards)}",
                "collect",
                item.validator.account,
            )
            for item in overview.positions
            if item.rewards != "0"
        ),
        *(
            (
                f"Take out of {item.validator.title} · {xian(item.amount)}",
                "take_out",
                item.validator.account,
            )
            for item in overview.positions
            if not item.validator.penalty
        ),
        *(
            (
                f"Stake {'more ' if item.account in held else ''}with {item.title} · {item.status} "
                f"· keeps {item.fee} % · {staking.short_address(item.account)}",
                "stake",
                item.account,
            )
            for item in overview.validators
            if item.open
        ),
    ]
    return [(label, Choice(account, kind, target)) for label, kind, target in options]


def interactive(ctx: typer.Context, choice: Choice) -> None:
    """Continue the step picked in the full-screen wallet in the owner's terminal."""
    typer.echo(f"Staking  /  {OPERATIONS[choice.kind]}")
    amount = None
    if choice.kind == "stake":
        amount = typer.prompt("Amount in XIAN")
    elif choice.kind == "take_out":
        amount = typer.prompt("Amount in XIAN, or all", default="all")
    out = Path(typer.prompt("New proposal file"))
    if choice.kind == "stake":
        stake(ctx, choice.target, amount, choice.account, out)
    elif choice.kind == "take_out":
        take_out(ctx, choice.target, choice.account, out, None if amount == "all" else amount)
    elif choice.kind == "collect":
        collect(ctx, choice.target, choice.account, out)
    else:
        fetch(ctx, int(choice.target), choice.account, out)


@stakes.command()
def stake(ctx: typer.Context, validator: Target, amount: str, sender: Sender, out: Out) -> None:
    """Prepare the exact permission when it is missing, then the stake. Run it for each."""
    target = resolve_address(ctx, validator, "contact")
    save_step(
        ctx,
        sender,
        out,
        lambda overview, funds: staking.stake_step(overview, funds, target, amount),
    )


@stakes.command("take-out")
def take_out(
    ctx: typer.Context,
    validator: Target,
    sender: Sender,
    out: Out,
    amount: Annotated[str | None, typer.Argument(help="Everything when left out.")] = None,
) -> None:
    """Prepare to take stake out. It is free some days later: then move it with fetch."""
    target = resolve_address(ctx, validator, "contact")
    save_step(ctx, sender, out, lambda overview, _: staking.take_out_step(overview, target, amount))


@stakes.command()
def collect(ctx: typer.Context, validator: Target, sender: Sender, out: Out) -> None:
    """Prepare to collect the rewards from a validator."""
    target = resolve_address(ctx, validator, "contact")
    save_step(ctx, sender, out, lambda overview, _: staking.collect_step(overview, target))


@stakes.command()
def fetch(
    ctx: typer.Context,
    number: Annotated[int, typer.Argument(help="Number of the entry in staking show.")],
    sender: Sender,
    out: Out,
) -> None:
    """Prepare to move taken out stake to the wallet once it is free."""
    save_step(ctx, sender, out, lambda overview, _: staking.fetch_step(overview, number, now()))


def save_step(
    ctx: typer.Context, sender: str, out: Path, choose: Callable[[Overview, Funds], Step]
) -> None:
    address = resolve_address(ctx, sender)
    step, plan, review, fee = asyncio.run(
        prepare_step(ctx.obj.node(), ctx.obj.store, address, choose)
    )
    write_new(out, plan.model_dump_json() + "\n")
    data = step_data(step, plan, review, fee, out)
    if ctx.obj.as_json:
        ctx.obj.emit(data)
    else:
        show_step(data)


async def prepare_step(node, store, account: str, choose) -> tuple[Step, CallPlan, Review, str]:
    network = await staking_network(node)
    await require_settled(
        node, store, network, account, lambda row: row.contract == staking.STAKING
    )
    async with node.client as client:
        overview = await staking.read_overview(client, account)
        funds = await staking.read_funds(client, account)
    step = choose(overview, funds)
    permitted = step.kind != "stake" or staking.is_allowed(overview, step)
    call = step.call if permitted else step.permission
    try:
        plan = await prepare_call(node, store, account, *call, None, 300)
    except WalletError as exc:
        if exc.code == "simulation_failed" and (sentence := staking.refusal(str(exc))):
            raise WalletError("staking_refused", sentence) from exc
        raise
    if plan.network != network:
        raise WalletError("network_mismatch", "The network changed during preparation.")
    funds = funds.quoted(plan._fee_policy)
    if step.kind != "stake":
        staking.require_fee(funds, plan.chi_limit)
    elif permitted:
        staking.require_room(overview, funds, step, plan.chi_limit)
    review = staking.review_step(overview, step, funds, plan.chi_limit)
    return step, plan, review, staking.decimal_text(funds.fee(plan.chi_limit))


def step_data(step: Step, plan: CallPlan, review: Review, fee: str, out: Path) -> dict:
    allowing = plan.function == "approve"
    hint = None
    if step.kind == "stake":
        hint = (
            "Step 1 of 2: allow the staking contract to take exactly this amount. "
            "Nothing is staked before step 2."
            if allowing
            else "Step 2 of 2: this stakes the amount."
        )
    return {
        "operation": "allow" if allowing else step.kind,
        "validator": step.validator,
        "amount": step.amount,
        **asdict(review),
        "step": hint,
        "fee_at_most": fee,
        "chi_estimate": plan.chi_estimate,
        "chi_limit": plan.chi_limit,
        "proposal_file": str(out),
        "proposal_id": plan.proposal_id,
        "next": "Approve and submit this proposal."
        + (
            " After its completed receipt, run the same command with a new --out file to stake."
            if allowing
            else ""
        ),
    }


def show_step(data: dict) -> None:
    lines = [
        f"{data['title']}  {xian(data['amount'])}",
        *(f"{label}  {value}" for label, value in data["rows"].items()),
        *(f"- {fact}" for fact in data["facts"]),
        *(f"Warning: {warning}" for warning in data["warnings"]),
        *([data["step"]] if data["step"] else []),
        f"Network fee  at most {xian(data['fee_at_most'])}",
        f"Proposal  {data['proposal_id']}",
        f"Saved in  {visible(data['proposal_file'])}",
        data["next"],
    ]
    typer.echo("\n".join(lines))
