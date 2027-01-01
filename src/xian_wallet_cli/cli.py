"""Typer entry point for people and automation."""

import asyncio
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.text import Text
from xian_py.exception import XianException
from xian_py.wallet import Wallet

from . import staking_cli, upgrade_cli  # noqa: F401  (adds account upgrade)
from .accounts_cli import PasswordFile, accounts, password_for, receive
from .activity import Activity, Journal, by_sender, refresh_activity, reserve_signing
from .agent_cli import agent, grants, inbox
from .apps import show_apps
from .chain import (
    Finality,
    Rpc,
    now,
    signing_state,
    submit_transfer,
)
from .chain_apps import dex, message, nft
from .domain import (
    MAX_TTL,
    AccountAuthority,
    Approval,
    Contract,
    Digest,
    Proposal,
    UnsignedPayload,
    WalletError,
    exact_amount,
    read_arguments,
    read_proposal,
)
from .fiat import Currency, worth
from .files import load_document, read_key, read_private_text, write_new
from .names import names
from .payments import payments
from .presentation import ReviewApp, preview_data, render_preview, visible
from .private_cli import Fingerprint, private
from .profiles import (
    Token,
    contacts,
    dollar_token_of,
    networks,
    own_addresses,
    resolve_address,
    resolve_rpc,
    tokens,
    transfer_inputs,
)
from .proposals import EVERYTHING, everything, prepare_call, prepare_payload, prepare_transfer
from .review_facts import facts_now, needs_person
from .shielded import Authorize, ReviewOnly, shielded
from .state import Store, default_home
from .vault import AccountBackup
from .walletconnect_cli import walletconnect

SCHEMA = "xian-wallet-cli/v1"
InCurrency = Annotated[
    Currency | None,
    typer.Option(
        "--in",
        case_sensitive=False,
        help="Also show what the XIAN is worth, by the DEX of the network.",
    ),
]
Wait = Annotated[float, typer.Option(min=0.1, max=120)]


def shown_fields(data: dict):
    """The fields as a person reads them: groups opened up, unknown ones left out."""
    for key, value in data.items():
        if isinstance(value, dict):
            yield from shown_fields(value)
        elif isinstance(value, bool):
            yield key, "yes" if value else "no"
        elif value is not None:
            yield key, value


@dataclass(frozen=True)
class Output:
    as_json: bool
    rpc_url: str | None
    store: Store
    network: str | None

    def node(self):
        return resolve_rpc(self.store, self.rpc_url, self.network, Rpc)

    def value_in(self, currency: Currency | None):
        """Tells what an amount of XIAN is worth, None if nobody asked for that."""
        if currency is None:
            return None
        dollar_token = dollar_token_of(self.store, self.rpc_url, self.network)
        return lambda amount: worth(self.node(), dollar_token, currency, amount)

    def emit(self, data: dict) -> None:
        if self.as_json:
            typer.echo(json.dumps({"schema": SCHEMA, "data": data}, ensure_ascii=True))
            return
        console = Console()
        for key, value in shown_fields(data):
            console.print(
                Text(f"{key.replace('_', ' ').capitalize()}  {visible(value)}", overflow="fold")
            )

    def plan(self, plan: Proposal, *, offline: bool = False) -> None:
        facts = None if offline else facts_now(self.node, plan)
        if self.as_json:
            self.emit(preview_data(plan, facts))
        else:
            render_preview(Console(), plan, facts)

    def note(self, text: str) -> None:
        if not self.as_json:
            typer.echo(text)

    def finality(self, result: Finality) -> None:
        self.emit(result.model_dump(mode="json", exclude_none=True))
        if result.status != "completed":
            raise typer.Exit(3 if result.status == "pending" else 1)

    def fail(self, code: str, message: str) -> None:
        # Even an invoice accidentally pasted into a filename/alias must stay out of error logs.
        message = re.sub(r"""(?i)xmi1:[^\s'"()]*""", "[private invoice omitted]", message)
        if self.as_json:
            typer.echo(json.dumps({"schema": SCHEMA, "error": {"code": code, "message": message}}))
        else:
            Console(stderr=True).print(Text(visible(message), style="bold red"))
        raise typer.Exit(2)


TOKENS_PER_PAGE = 200


class WalletGroup(typer.core.TyperGroup):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except WalletError as exc:
            ctx.obj.fail(exc.code, str(exc))
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            field = ".".join(str(part) for part in error["loc"])
            ctx.obj.fail("invalid_input", f"{field or 'Input'}: {error['msg']}")
        except XianException as exc:
            ctx.obj.fail("rpc_error", str(exc))
        except sqlite3.Error:
            ctx.obj.fail("state_error", "Could not read or update wallet state.")
        except OSError as exc:
            ctx.obj.fail("io_error", str(exc))


app = typer.Typer(
    cls=WalletGroup,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Manage Xian accounts, transactions and wallet approvals.",
)


app.add_typer(accounts, name="account")
app.add_typer(inbox, name="inbox")
app.add_typer(grants, name="grant")
app.add_typer(agent, name="agent")
app.add_typer(dex, name="dex")
app.add_typer(nft, name="nft")
app.add_typer(message, name="message")
app.add_typer(payments, name="x402")
app.add_typer(names, name="names")
app.add_typer(private, name="private")
app.add_typer(shielded, name="shielded")
app.add_typer(staking_cli.stakes, name="staking")
app.add_typer(walletconnect, name="walletconnect")
app.add_typer(contacts, name="contact")
app.add_typer(networks, name="network")
app.add_typer(tokens, name="token")
app.command("apps")(show_apps)
app.command()(receive)


@app.callback()
def main(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Emit versioned JSON on stdout.")] = False,
    rpc: Annotated[str | None, typer.Option(envvar="XIAN_WALLET_RPC")] = None,
    home: Annotated[Path | None, typer.Option(envvar="XIAN_WALLET_HOME")] = None,
    network: Annotated[str | None, typer.Option(help="Named network profile.")] = None,
) -> None:
    ctx.obj = Output(as_json, rpc, Store(home or default_home()), network)


@app.command()
def generate(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option(help="New private-key file, created with mode 0600.")],
) -> None:
    """Create an Ed25519 key file, for networks without strict accounts."""
    wallet = Wallet()
    write_new(out, wallet.private_key + "\n")
    ctx.obj.emit({"address": wallet.public_key, "key_file": str(out)})


@app.command()
def balance(
    ctx: typer.Context,
    address: Annotated[str | None, typer.Argument()] = None,
    token: str = "currency",
    private_wallet: Annotated[
        Path | None, typer.Option(help="Read this encrypted private XIAN wallet.")
    ] = None,
    password_file: PasswordFile = None,
    currency: InCurrency = None,
) -> None:
    """Read a public balance or refresh a private XIAN wallet."""
    if currency is not None and (private_wallet is not None or token != "currency"):
        raise WalletError("invalid_options", "--in shows what a public balance of XIAN is worth.")
    if private_wallet is not None:
        if address or token != "currency":
            raise WalletError(
                "invalid_options", "For a private balance, use only --private-wallet WALLET."
            )
        from .shielded import balance as private_balance

        return private_balance(ctx, private_wallet, password_file)
    if not address or password_file is not None:
        raise WalletError("invalid_options", "Enter an account or use --private-wallet WALLET.")
    output: Output = ctx.obj
    address = resolve_address(ctx, address)
    contract = TypeAdapter(Contract).validate_python(token)
    node = output.node()
    value = output.value_in(currency)

    async def read() -> dict:
        if contract != "currency":
            amount = await node.balance(address, contract)
            return {"address": address, "amount": amount, "asset": contract}
        amount = await node.balance(address)
        estimate = {"estimate": await value(amount)} if value else {}
        return {"address": address, "amount": amount, "asset": "XIAN", **estimate}

    output.emit(asyncio.run(read()))


@app.command("send")
@app.command()
def prepare(
    ctx: typer.Context,
    sender: Annotated[str, typer.Option("--from", help="Sender's public address.")],
    recipient: Annotated[
        str,
        typer.Option(
            "--to", help="Public address, or one-time invoice file with --private-wallet."
        ),
    ],
    amount: Annotated[
        str, typer.Option(help='Positive, exact decimal amount, or "max" for all of it.')
    ],
    out: Annotated[
        Path | None, typer.Option(help="New proposal file (owner-only for private XIAN).")
    ] = None,
    chi_limit: Annotated[int | None, typer.Option(min=1, max=2**53 - 1)] = None,
    expires_in: Annotated[int, typer.Option(min=1, max=MAX_TTL)] = 300,
    token: Annotated[str, typer.Option(help="Fungible token contract.")] = "currency",
    private_wallet: Annotated[
        Path | None,
        typer.Option(help="Pay from a private XIAN wallet. --from is the public fee payer."),
    ] = None,
    password_file: PasswordFile = None,
    invoice_fingerprint: Fingerprint = None,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
    yes: Annotated[
        bool, typer.Option("--yes", help="Prepare a private draft after your own review.")
    ] = False,
) -> None:
    """Prepare a public transfer or a private XIAN payment for separate approval."""
    if private_wallet is not None:
        if token != "currency" or expires_in != 300:
            raise WalletError(
                "invalid_options",
                "Private payments use native XIAN and a five-minute approval window.",
            )
        from .private_cli import send

        return send(
            ctx,
            private_wallet,
            sender,
            amount,
            Path(recipient),
            out,
            password_file,
            chi_limit,
            yes,
            invoice_fingerprint=invoice_fingerprint,
            authorize_record=authorize_record,
            review_only=review_only,
        )
    if out is None:
        raise WalletError("invalid_options", "Provide --out for the proposal.")
    if (
        password_file is not None
        or yes
        or invoice_fingerprint is not None
        or authorize_record
        or review_only
    ):
        raise WalletError(
            "invalid_options", "--password-file and --yes apply only to private wallets."
        )
    output: Output = ctx.obj
    inputs = transfer_inputs(ctx, sender, recipient, reads_chain=amount == EVERYTHING)
    node, sender, recipient = inputs.node, inputs.sender, inputs.recipient
    maximum = None
    if amount == EVERYTHING:
        maximum = asyncio.run(everything(node, sender, recipient, token, chi_limit))
        amount = maximum.amount
    if token == "currency":
        proposal = prepare_transfer(
            node,
            output.store,
            sender,
            recipient,
            amount,
            chi_limit,
            expires_in,
            expected_network=inputs.network,
        )
    else:
        args = {"to": recipient, "amount": {"__fixed__": exact_amount(amount)}}
        proposal = prepare_call(
            node,
            output.store,
            sender,
            token,
            "transfer",
            args,
            chi_limit,
            expires_in,
            expected_network=inputs.network,
        )
    plan = asyncio.run(proposal)
    if maximum is not None:
        maximum.check(plan)
    write_new(out, plan.model_dump_json() + "\n")
    output.plan(plan)


@app.command()
def preview(ctx: typer.Context, proposal: Path) -> None:
    """Review a proposal without connecting to a node."""
    ctx.obj.plan(read_proposal(proposal), offline=True)


def require_terminal(output: Output) -> None:
    if output.as_json or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise WalletError("terminal_required", "This action requires an interactive terminal.")


@app.command()
def ui(ctx: typer.Context, proposal: Path | None = None, currency: InCurrency = None) -> None:
    """Open the wallet or review a specific proposal."""
    from .dashboard import WalletApp

    require_terminal(ctx.obj)
    if proposal is None:
        action = WalletApp(ctx.obj.store, ctx.obj.node, ctx.obj.value_in(currency)).run()
        if isinstance(action, staking_cli.Choice):
            staking_cli.interactive(ctx, action)
        elif action is not None:
            from .private_cli import interactive

            interactive(ctx, action)
    else:
        plan = read_proposal(proposal)
        ReviewApp(plan, facts=facts_now(ctx.obj.node, plan)).run()


@app.command()
def approve(
    ctx: typer.Context,
    proposal: Path,
    out: Annotated[Path, typer.Option(help="New signed approval JSON file.")],
    key_file: Annotated[
        Path | None, typer.Option(help="Owner-only sender private-key file.")
    ] = None,
    account: Annotated[str | None, typer.Option(help="Named encrypted signing account.")] = None,
    active_backup: Annotated[
        Path | None, typer.Option(help="Owner-only encrypted hybrid active backup.")
    ] = None,
    authority: Annotated[
        Path | None, typer.Option(help="Current public registry record exported by a trusted node.")
    ] = None,
    password_file: PasswordFile = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Use only after authenticated approval.")
    ] = False,
    textual: Annotated[bool, typer.Option("--textual", help="Use the full-screen review.")] = False,
    expected_proposal_id: Annotated[
        str | None, typer.Option(help="Match the exact ID returned by trusted local preparation.")
    ] = None,
    replaces: Annotated[
        str | None, typer.Option(help="Previously signed hash using this nonce.")
    ] = None,
) -> None:
    """Review and sign one proposal on the wallet owner's machine."""
    output: Output = ctx.obj
    plan = read_proposal(proposal)
    plan.require_unexpired(now())
    if expected_proposal_id is not None and expected_proposal_id.upper() != plan.proposal_id:
        raise WalletError("proposal_mismatch", "This proposal differs from the expected ID.")
    if replaces is not None:
        replaces = TypeAdapter(Digest).validate_python(replaces.upper())
    require_acceptance(output, plan, yes, textual, replaces)
    trusted = load_document(authority, AccountAuthority) if authority else None
    if active_backup is not None:
        if account or key_file or trusted is None:
            raise WalletError(
                "invalid_options",
                "Hybrid signing requires an active backup and independent authority file.",
            )
        wallet = unlock_active(active_backup, password_for(ctx, password_file))
    elif trusted is not None and account is None:
        raise WalletError("wrong_signer", "An authority file needs --account or --active-backup.")
    else:
        wallet = choose_signer(ctx, plan, account, key_file, password_file)
    state = asyncio.run(signing_state(output.node, plan, trusted))
    proof = reserve_signing(output.store, plan, wallet, replaces=replaces, **state)
    Journal(output.store).record(plan, proof, state["authority"])
    write_new(out, proof.model_dump_json(indent=2) + "\n")
    output.emit(
        {"proposal_id": proof.proposal_id, "tx_hash": proof.tx_hash, "approval_file": str(out)}
    )


def require_acceptance(
    output: Output, plan: Proposal, yes: bool, textual: bool, replaces: str | None
) -> None:
    if yes and textual:
        raise WalletError("invalid_options", "Choose either --yes or --textual.")
    if yes and needs_person(plan):
        raise WalletError(
            "person_required",
            "A payout of the treasury needs a person each time. Approve it without --yes.",
        )
    if yes:
        return
    require_terminal(output)
    if replaces and not typer.confirm(
        f"The original transaction {replaces} is still relayable. Review a competing transaction?"
    ):
        raise WalletError("approval_cancelled", "Replacement cancelled.")
    if textual:
        accepted = ReviewApp(plan, facts=facts_now(output.node, plan), allow_sign=True).run()
    else:
        output.plan(plan)
        accepted = typer.confirm("Approve and sign this transfer?")
    if not accepted:
        raise WalletError("approval_cancelled", "Transfer approval cancelled.")


def unlock_active(active_backup: Path, password: str):
    from cryptography.exceptions import InvalidTag

    from .domain import hybrid_sdk

    sdk = hybrid_sdk()
    data = read_private_text(active_backup, label="active backup", max_bytes=100_000)
    try:
        return sdk.HybridWallet(sdk.decrypt_backup(data, password))
    except (ValueError, InvalidTag) as exc:
        raise WalletError("invalid_backup", "Unable to unlock the hybrid active backup.") from exc


def choose_signer(
    ctx, plan: Proposal, account: str | None, key_file: Path | None, password_file: Path | None
):
    if (account is None) == (key_file is None):
        raise WalletError("signer_required", "Choose one signing account or key file.")
    if key_file is not None:
        return read_key(key_file)
    backup = ctx.obj.store.read("account", account, AccountBackup)
    return backup.signer(password_for(ctx, password_file), plan.network.chain_id, plan.sender)


@app.command()
def submit(
    ctx: typer.Context,
    proposal: Path,
    approval: Annotated[Path, typer.Option(help="Signed approval for this proposal.")],
    wait: Wait = 12,
) -> None:
    """Broadcast the approved transfer and report its outcome by hash."""
    output: Output = ctx.obj
    plan = read_proposal(proposal)
    proof = load_document(approval, Approval)
    node = output.node()
    journal = Journal(output.store)

    def record_attempt(tx_hash):
        journal.update(plan.network, Finality(tx_hash=tx_hash, status="pending"))

    result = asyncio.run(
        submit_transfer(
            node, plan, proof, wait, on_verified=journal.record, on_broadcast=record_attempt
        )
    )
    journal.update(plan.network, result)
    output.finality(result)


@app.command()
def receipt(ctx: typer.Context, tx_hash: str, wait: Wait = 12) -> None:
    """Look up a transfer without broadcasting or signing."""
    output: Output = ctx.obj
    tx_hash = TypeAdapter(Digest).validate_python(tx_hash.strip().upper())
    node = output.node()
    result = asyncio.run(node.wait(tx_hash, wait))
    if result is not None and any(
        item.tx_hash == tx_hash for item in output.store.entries("activity", Activity)
    ):
        Journal(output.store).update(asyncio.run(node.identity()), result)
    output.finality(result or Finality(tx_hash=tx_hash, status="pending"))


@app.command("prepare-call")
def create_call(
    ctx: typer.Context,
    sender: Annotated[str, typer.Option("--from")],
    contract: Annotated[str, typer.Option()],
    function: Annotated[str, typer.Option()],
    args: Annotated[Path, typer.Option(help="JSON object containing exact typed arguments.")],
    out: Annotated[Path, typer.Option()],
    chi_limit: Annotated[int | None, typer.Option(min=1, max=2**53 - 1)] = None,
    expires_in: Annotated[int, typer.Option(min=1, max=MAX_TTL)] = 300,
) -> None:
    """Simulate and prepare a typed Xian contract call."""
    output: Output = ctx.obj
    plan = asyncio.run(
        prepare_call(
            output.node(),
            output.store,
            resolve_address(ctx, sender),
            contract,
            function,
            read_arguments(args),
            chi_limit,
            expires_in,
        )
    )
    write_new(out, plan.model_dump_json() + "\n")
    output.plan(plan)


@app.command()
def portfolio(ctx: typer.Context, address: str) -> None:
    """Read the balances of XIAN and your tokens, and find tokens you never added."""
    output: Output = ctx.obj
    address = resolve_address(ctx, address)
    node = output.node()

    async def read():
        network = await node.identity()
        watched = [t for t in output.store.entries("token", Token) if t.network == network]
        assets = {"currency": "XIAN", **{item.contract: item.name for item in watched}}
        balances = [
            {"contract": contract, "asset": name, "amount": await node.balance(address, contract)}
            for contract, name in assets.items()
        ]
        return balances, await found_tokens(node, address, set(assets))

    balances, found = asyncio.run(read())
    if output.as_json:
        output.emit({"address": address, "balances": balances, "found": found})
        return
    lines = [address, *(f"{row['asset']}  {row['amount']}" for row in balances)]
    if found is None:
        lines.append("This node keeps no history, so it can't tell about tokens you never added.")
    elif found:
        lines += [
            "",
            "Found on this address, but never added:",
            *(f"{row['asset']} ({row['contract']})  {row['amount']}" for row in found),
            "Anyone can send a token with any name. Add only those you expect: "
            "token watch NAME CONTRACT.",
        ]
    typer.echo("\n".join(map(visible, lines)))


async def found_tokens(node, address: str, listed: set[str]) -> list[dict] | None:
    """The other tokens of an address, None if the node keeps no history."""
    found, offset = {}, 0
    try:
        async with node.client as client:
            while True:
                page = await client.get_token_balances(
                    address, limit=TOKENS_PER_PAGE, offset=offset
                )
                for item in page.items:
                    if item.contract not in listed:
                        found[item.contract] = {
                            "contract": item.contract,
                            "asset": item.symbol or item.contract,
                            "amount": item.balance,
                        }
                offset += len(page.items)
                if not page.items or offset >= page.total:
                    return list(found.values())
    except XianException:
        return None


@app.command()
def activity(
    ctx: typer.Context,
    account: str | None = None,
    refresh: bool = False,
    only_private: Annotated[
        bool,
        typer.Option(
            "--private", help="Show private XIAN and deposit allowances on the selected network."
        ),
    ] = False,
) -> None:
    """List your device's transactions. Filter private XIAN with --private."""
    output: Output = ctx.obj
    senders = own_addresses(ctx, account) if account else None
    if refresh:
        asyncio.run(refresh_activity(output.node(), output.store, senders))
    if only_private:
        from .private_cli import private_activity, show_device_activity

        history = private_activity(output.store, asyncio.run(output.node().identity()), senders)
        if output.as_json:
            output.emit({"activity": history})
        else:
            show_device_activity(history)
        return
    rows = output.store.entries("activity", Activity)
    rows = sorted(rows, key=lambda row: row.timestamp, reverse=True)
    output.emit({"activity": [row.model_dump() for row in rows if by_sender(row, senders)]})


@app.command()
def incoming(
    ctx: typer.Context,
    address: str,
    token: str = "currency",
    limit: Annotated[int, typer.Option(min=1, max=200)] = 100,
    offset: Annotated[int, typer.Option(min=0)] = 0,
) -> None:
    """Find incoming transfers in a page of the token's indexed events."""
    contract = TypeAdapter(Contract).validate_python(token)
    account = resolve_address(ctx, address)
    ctx.obj.emit(asyncio.run(ctx.obj.node().incoming(account, contract, limit, offset)))


@app.command("prepare-payload")
def prepare_unsigned_payload(
    ctx: typer.Context,
    payload_file: Path,
    out: Annotated[Path, typer.Option()],
) -> None:
    """Review a supplied unsigned transaction without rewriting its nonce or limit."""
    payload = UnsignedPayload.model_validate(read_arguments(payload_file))
    plan = asyncio.run(prepare_payload(ctx.obj.node(), ctx.obj.store, payload))
    write_new(out, plan.model_dump_json() + "\n")
    ctx.obj.plan(plan)


@app.command()
def call(
    ctx: typer.Context,
    contract: str,
    function: str,
    args: Annotated[Path, typer.Option()],
    sender: Annotated[str | None, typer.Option("--from")] = None,
) -> None:
    """Read a contract result without signing or broadcasting."""
    from xian_runtime_types.encoding import encode_wire

    from .domain import Function

    node = ctx.obj.node()
    address = resolve_address(ctx, sender) if sender else None
    contract = TypeAdapter(Contract).validate_python(contract)
    function = TypeAdapter(Function).validate_python(function)
    result = asyncio.run(node.call(contract, function, read_arguments(args), sender=address))
    ctx.obj.emit({"result": json.loads(encode_wire(result))})
