"""The shared transaction review for terminal and full-screen use."""

import io
import json
from datetime import UTC, datetime

import qrcode
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Collapsible, Footer, Static
from xian_py import chi_estimate_margin
from xian_py.fees import execution_fee, fee_reservation

from .chain import now
from .domain import (
    CallPlan,
    Plan,
    PrivatePlan,
    Proposal,
    native_pool_operation,
    require_simulatable,
    xian_value,
)
from .registry import REGISTRY
from .review_facts import (
    ACCOUNT_NAME,
    NAME_CALLS,
    TOKEN_UNREADABLE,
    Facts,
    name_review,
    needs_person,
    payout_review,
)
from .routes import is_swap

ACCENT = "#adff2f"


def address_qr(address: str) -> str:
    graphic = qrcode.QRCode(border=2)
    graphic.add_data(address)
    output = io.StringIO()
    graphic.print_ascii(out=output, tty=False)
    return output.getvalue()


def visible(value: object) -> str:
    """Outside text for one terminal field. Escape what steers a terminal or cannot be seen."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in str(value)
    )


def expiry_text(plan: Proposal) -> str:
    return datetime.fromtimestamp(plan.expires_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


type Reviewed = tuple[str, str, list[tuple[str, str]]]


def reviewed_action(plan: Proposal, facts: Facts | None = None) -> Reviewed:
    if needs_person(plan):
        return payout_review(plan, facts)
    if isinstance(plan, Plan):
        return "Review transfer", f"{plan.amount} XIAN", [("To", plan.recipient)]
    if isinstance(plan, PrivatePlan):
        return reviewed_private(plan)
    if plan.contract == REGISTRY and plan.function in NAME_CALLS:
        return name_review(plan, facts)
    require_simulatable(plan.contract, plan.function, plan.kwargs)
    args = plan.payload["kwargs"]
    if is_swap(plan.contract, plan.function):
        return swap_review(plan, facts)
    if plan.contract == "validators":
        found = reviewed_staking(plan.function, args)
    else:
        found = reviewed_token(plan, args)
    return found or ("Review contract call", f"{plan.contract}.{plan.function}", [])


def reviewed_private(plan: PrivatePlan) -> Reviewed:
    intent = (
        [
            (
                "Private payment",
                "Match the proposal ID from your trusted local review "
                "of the amount and invoice. The public record hides both.",
            )
        ]
        if plan.function == "pay"
        else []
    )
    if "amount_atoms" in plan.public_record:
        amount = xian_value(plan.public_record["amount_atoms"])
        intent.append(("Public amount", f"{amount} XIAN"))
    return (
        "Review private XIAN call",
        plan.function,
        [
            *intent,
            ("Pool ID", plan.pool_id),
            *[
                (key.replace("_", " ").capitalize(), str(value))
                for key, value in plan.public_record.items()
            ],
        ],
    )


def reviewed_token(plan: CallPlan, args: dict) -> Reviewed | None:
    if plan.function == "approve" and set(args) == {"amount", "to"}:
        return (
            "Review allowance",
            f"{wire_amount(args['amount'])} {plan.contract}",
            [
                ("Spender", visible(args["to"])),
            ],
        )
    if plan.function == "transfer" and set(args) == {"token_id", "to"}:
        return (
            "Review NFT transfer",
            f"{plan.contract} / {visible(args['token_id'])}",
            [
                ("To", visible(args["to"])),
            ],
        )
    if plan.function == "transfer" and set(args) == {"amount", "to"}:
        return (
            "Review token transfer",
            f"{wire_amount(args['amount'])} {plan.contract}",
            [
                ("To", visible(args["to"])),
            ],
        )
    return None


def reviewed_staking(function: str, args: dict) -> Reviewed | None:
    amount = f"{wire_amount(args.get('amount'))} XIAN"
    match function, sorted(args):
        case "delegate", ["amount", "validator"]:
            return "Review stake", amount, [("With", visible(args["validator"]))]
        case "undelegate", ["amount", "validator"]:
            return "Review taking out", amount, [("From", visible(args["validator"]))]
        case "claim_rewards", ["validator"]:
            return "Review collecting rewards", "Rewards", [("From", visible(args["validator"]))]
        case "claim_unbond", ["unbond_id"]:
            number = visible(args["unbond_id"])
            return "Review move to wallet", f"Taken out stake, number {number}", []
    return None


def swap_review(plan: CallPlan, facts: Facts | None) -> Reviewed:
    args = plan.payload["kwargs"]
    known = facts or {}
    minimum = wire_amount(args.get("amountOutMin"))
    return (
        "Review swap",
        f"{wire_amount(args.get('amountIn'))} {visible(args.get('src'))}",
        [
            ("Minimum received", f"{minimum} {known.get('Token', '')}".strip()),
            ("Recipient", visible(args.get("to"))),
            ("Route", known["Route"]) if "Route" in known else ("Warning", TOKEN_UNREADABLE),
        ],
    )


def wire_amount(value) -> str:
    if isinstance(value, dict) and set(value) == {"__fixed__"}:
        value = value["__fixed__"]
    return visible(value)


def action_title(plan: Proposal) -> str:
    return reviewed_action(plan)[0]


def primary_detail(plan: Proposal) -> str:
    return reviewed_action(plan)[1]


# Extra chi not worth a warning: half of the 10-chi margin a DEX adds to a swap.
ACCEPTED_EXTRA_CHI = 5


def fee_warning(plan: Proposal) -> str | None:
    """What a chi limit above the need costs, in the words of the other Xian wallets.

    A transaction pays the chi it uses plus half of the chi it leaves unused."""
    if plan._fee_policy and plan._fee_policy["tx_fee_mode"] == "free_metered":
        return None
    needed = plan.chi_estimate
    if needed == 0:  # A private call has no simulated cost.
        return None
    unused = plan.chi_limit - needed
    extra = unused // 2
    margin = chi_estimate_margin(plan.payload["contract"], plan.payload["function"])
    if extra <= max(ACCEPTED_EXTRA_CHI, margin // 2):
        return None
    if extra >= needed:
        return (
            f"This chi limit is {round(plan.chi_limit / needed):,}x what the call needs "
            f"({needed:,} chi). On paid networks half of unused chi is charged, "
            f"about {extra:,} extra."
        )
    return (
        f"This chi limit leaves {unused:,} chi unused. "
        "On paid networks half of unused chi is charged, "
        f"about {extra:,} more than the call needs ({needed:,} chi)."
    )


def rows(plan: Proposal, facts: Facts | None = None) -> list[tuple[str, str]]:
    warning = fee_warning(plan)
    fees = []
    if policy := plan._fee_policy:
        fees = [
            ("Estimated fee", f"{execution_fee(plan.chi_estimate, policy):f} XIAN"),
            ("Fee reservation", f"{fee_reservation(plan.chi_limit, policy):f} XIAN"),
        ]
    scope = [
        ("Public fee payer" if isinstance(plan, PrivatePlan) else "From", plan.sender),
        ("Network", plan.network.chain_id),
        (
            "Chi limit",
            f"{plan.chi_limit:,} (locally chosen ceiling)"
            if isinstance(plan, PrivatePlan) and plan.chi_estimate == 0
            else f"{plan.chi_limit:,} (est. {plan.chi_estimate:,})",
        ),
        *fees,
        *([("Fee warning", warning)] if warning else []),
        ("Expires", expiry_text(plan)),
    ]
    _, _, details = reviewed_action(plan, facts)
    if facts and ACCOUNT_NAME in facts:
        details = [*details, (ACCOUNT_NAME, visible(facts[ACCOUNT_NAME]))]
    if isinstance(plan, (Plan, PrivatePlan)):
        return [*details, *scope]
    arguments = json.dumps(plan.payload["kwargs"], ensure_ascii=True, indent=2)
    return [*details, *scope, ("Arguments", arguments)]


def preview_data(plan: Proposal, facts: Facts | None = None) -> dict:
    data = {
        **plan.model_dump(mode="json"),
        "proposal_id": plan.proposal_id,
        "action": f"{plan.payload['contract']}.{plan.payload['function']}",
        "expired": now() >= plan.expires_at,
        "payload": plan.payload,
    }
    if native_pool_operation(plan.payload["contract"], plan.payload["function"]):
        # The owner-only proposal file contains a bearer record. Agent/JSON review never exports it.
        data.pop("kwargs", None)
        data["payload"] = {key: value for key, value in plan.payload.items() if key != "kwargs"}
        if isinstance(plan, PrivatePlan):
            data["public_record"] = plan.public_record
    data["review"] = {
        "title": action_title(plan),
        "summary": primary_detail(plan),
        "fields": dict(rows(plan, facts)),
    }
    if isinstance(plan, Plan):
        data["asset"] = "XIAN"
    return data


def render_preview(console: Console, plan: Proposal, facts: Facts | None = None) -> None:
    fields = [
        (
            "Amount" if isinstance(plan, Plan) else "Call",
            Text(primary_detail(plan), style=f"bold {ACCENT}"),
        ),
        *((label, Text(value, overflow="fold")) for label, value in rows(plan, facts)),
        ("Proposal ID", Text(plan.proposal_id, overflow="fold")),
    ]
    table = Table.grid(padding=(0, 2))
    if console.width >= 85:
        table.add_column(style="dim", no_wrap=True)
        table.add_column(overflow="fold")
        for label, value in fields:
            table.add_row(label, value)
    else:
        table.add_column(overflow="fold")
        for label, value in fields:
            if len(value) > console.width - 18:
                table.add_row(Text(label, style="dim"))
                table.add_row(value)
            else:
                table.add_row(Text.assemble((f"{label}  ", "dim"), value))
    label = "Expired" if now() >= plan.expires_at else action_title(plan)
    console.print(Panel(table, title=label, title_align="left", border_style=ACCENT))


class ReviewApp(App[bool]):
    TITLE = "Xian Wallet"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [("escape", "cancel", "Close")]
    CSS = """
    Screen { background: #000000; color: #ffffff; }
    VerticalScroll { height: 1fr; padding: 1 2; }
    .title { color: #adff2f; text-style: bold; }
    .amount { text-style: bold; margin: 1 0; }
    .label { color: #a0a0a0; }
    .value { height: auto; margin-bottom: 1; }
    .attribute { height: auto; }
    .expiry { margin-bottom: 1; }
    Collapsible { background: #111111; border: round #4d7f00; height: auto; }
    #actions { height: 3; padding: 0 2; background: #111111; }
    #actions Button { margin-right: 1; min-width: 0; width: auto; padding: 0 2; }
    #sign { background: #adff2f; color: #000000; }
    #sign:focus { text-style: bold underline; }
    Footer { background: #111111; color: #ffffff; }
    """

    def __init__(self, plan: Proposal, *, facts: Facts | None = None, allow_sign: bool = False):
        super().__init__()
        self.plan, self.facts = plan, facts
        self.allow_sign = allow_sign

    def compose(self) -> ComposeResult:
        expired = now() >= self.plan.expires_at
        with VerticalScroll():
            yield Static(f"Xian Wallet  /  {action_title(self.plan)}", classes="title")
            yield Static(Text(primary_detail(self.plan), overflow="fold"), classes="amount")
            fields = rows(self.plan, self.facts)
            identities, attributes = fields[:2], fields[2:]
            for label, value in identities:
                yield Static(label, classes="label")
                yield Static(Text(value, overflow="fold"), classes="value")
            for label, value in attributes:
                classes = "attribute expiry" if label == "Expires" else "attribute"
                yield Static(Text.assemble((f"{label}  ", "#a0a0a0"), value), classes=classes)
            if expired:
                yield Static("This proposal has expired.", classes="value")
            with Collapsible(title="Transaction details"):
                yield Static("Proposal ID", classes="label")
                yield Static(Text(self.plan.proposal_id, overflow="fold"), classes="value")
                yield Static("First block hash", classes="label")
                yield Static(
                    Text(self.plan.network.first_block_hash, overflow="fold"), classes="value"
                )
                yield Static(
                    Text(json.dumps(preview_data(self.plan)["payload"], indent=2), overflow="fold"),
                    classes="value",
                )
        with Horizontal(id="actions"):
            if self.allow_sign:
                yield Button("Approve and sign", id="sign", disabled=expired)
            yield Button("Close", id="close")
        yield Footer()

    @on(Button.Pressed, "#sign")
    def sign(self) -> None:
        self.exit(True)

    @on(Button.Pressed, "#close")
    def action_cancel(self) -> None:
        self.exit(False)
