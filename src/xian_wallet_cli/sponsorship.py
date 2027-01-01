"""Private payment sponsorship by encrypted handoff. No service or automatic signing."""

import asyncio
import hashlib
import secrets
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal

import typer
from pydantic import Field, StringConstraints, TypeAdapter, model_validator

from .accounts_cli import PasswordFile, password_for
from .chain import current_private_fee_limit, now
from .chain_apps import owner_review
from .domain import (
    NATIVE_POOL,
    Address,
    Document,
    Network,
    Timestamp,
    WalletError,
    atom_amount,
)
from .files import read_private_text, write_new
from .matrict import execute, locked_backup, save_backup
from .matrict_history import finalized_history
from .private_exchange import InvoiceKey, box, canonical_bytes, seal, unseal
from .private_fees import USUAL_CHI, read_public_xian
from .profiles import resolve_address
from .proposals import prepare_call
from .shielded import (
    Authorize,
    Out,
    encrypted_result,
    movement_review,
    movement_target,
    reviewed_kwargs,
)

KeyFile = Annotated[
    Path, typer.Option("--key-file", help="Separate owner-only sponsorship key file.")
]
PAY_LIMIT = USUAL_CHI["transfer"]
WINDOW = 900


class Request(Document):
    version: Literal["xian-sponsored-pay-v1"]
    network: Network
    pool_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    sponsor: Address
    chi: Annotated[int, Field(ge=PAY_LIMIT, le=PAY_LIMIT)]
    not_before: Timestamp
    expires_at: Timestamp
    record: Annotated[str, StringConstraints(max_length=130000)]

    @model_validator(mode="after")
    def valid_window(self):
        if self.expires_at - self.not_before != WINDOW:
            raise ValueError("Invalid sponsor window")
        # Reject malformed encodings before contacting the node.
        _ = self.record_hash
        return self

    @cached_property
    def record_hash(self):
        return hashlib.sha3_384(canonical_bytes(self.record)).hexdigest()

    def ready(self):
        current = now()
        if current < self.not_before:
            raise WalletError("sponsor_not_ready", "The agreed submission window has not opened.")
        if current >= self.expires_at:
            raise WalletError(
                "sponsor_expired",
                "The sponsor request expired. Check the ledger before creating another.",
            )


def identifier(text):
    return hashlib.sha256(text.encode()).hexdigest()


def open_request(path, key_file, expected_id):
    text = read_private_text(path, label="sponsor request", max_bytes=180000).strip()
    if identifier(text) != expected_id:
        raise WalletError("request_mismatch", "The encrypted request differs from the agreed ID.")
    cipher = box(key_file)
    try:
        raw = unseal(cipher, text)
        return Request.model_validate_json(raw)
    except (ValueError, WalletError) as exc:
        raise WalletError(
            "invalid_sponsor_request", "Cannot authenticate this payment request."
        ) from exc


def request_sponsor(
    ctx: typer.Context,
    wallet: Path,
    amount: Annotated[str, typer.Option(help="Private XIAN amount.")],
    recipient: Annotated[Path, typer.Option("--to")],
    sponsor: Annotated[str, typer.Option(help="Agreed public fee payer address.")],
    key_file: KeyFile,
    out: Out,
    password_file: PasswordFile = None,
    authorize_record: Authorize = False,
    invoice_fingerprint: str | None = None,
    invoice_key_file: InvoiceKey = None,
    delay_seconds: Annotated[int, typer.Option(min=0, max=2700)] = 0,
):
    """Create one encrypted pay request. The sponsor can relay it as soon as it is shared."""
    if not authorize_record and ctx.obj.as_json:
        raise WalletError(
            "record_authorization_required", "A relayable payment needs --authorize-record."
        )
    payer = TypeAdapter(Address).validate_python(sponsor)
    cipher = box(key_file)
    atoms = atom_amount(amount)
    invoice_box = box(invoice_key_file) if invoice_key_file else None
    if invoice_box is not None and secrets.compare_digest(bytes(cipher), bytes(invoice_box)):
        raise WalletError("same_exchange_key", "Use distinct keys for the recipient and sponsor.")
    target = movement_target(ctx, "transfer", str(recipient), invoice_fingerprint, invoice_box)

    async def create():
        node = ctx.obj.node()
        network = await node.identity()
        (await current_private_fee_limit(node, network)).check(PAY_LIMIT)
        scope, history = await finalized_history(node, network, ctx.obj.store)
        review = {
            **movement_review("transfer", atoms, target),
            "sponsor": payer,
            "chain": network.chain_id,
            "pool_id": scope["pool_id"],
            "sponsor_chi": PAY_LIMIT,
            "delay_seconds": delay_seconds,
            "warning": "The sponsor can relay even after expiry. Only the sponsor "
            "wallet enforces this window. The fee payer and time are public.",
        }
        owner_review(
            ctx,
            review,
            authorize_record,
            "Authorize this payment and release its record in an encrypted request?",
        )
        password = password_for(ctx, password_file, wallet="Private wallet")
        with locked_backup(wallet) as old:
            result = execute(
                "transfer",
                scope,
                password,
                backup=old,
                history=history,
                amount=atoms,
                recipient=target,
            )
            args = reviewed_kwargs(scope, result.get("transaction"), "pay", atoms, target)
            save_backup(wallet, encrypted_result(result), replace=True)
        start = now() + delay_seconds
        return Request(
            version="xian-sponsored-pay-v1",
            network=network,
            pool_id=scope["pool_id"],
            sponsor=payer,
            chi=PAY_LIMIT,
            not_before=start,
            expires_at=start + WINDOW,
            record=args["record"],
        )

    request = asyncio.run(create())
    text = seal(cipher, request.model_dump_json().encode())
    write_new(out, text + "\n")
    ctx.obj.emit(
        {
            "request_file": str(out),
            "request_id": identifier(text),
            "not_before": request.not_before,
            "expires_at": request.expires_at,
            "warning": "Share only with the agreed sponsor. Records can be relayed "
            "after expiry. Check your private balance before retrying.",
        }
    )


def check_payment(request, scope, history):
    result = execute("verify-payment", scope, record=request.record, history=history)
    if result.get("operation") != "pay" or result.get("record_hash") != request.record_hash:
        raise WalletError(
            "invalid_sponsored_payment", "The local verifier did not confirm the requested payment."
        )


def sponsor(
    ctx: typer.Context,
    path: Path,
    sender: Annotated[str, typer.Option("--from")],
    key_file: KeyFile,
    request_id: Annotated[
        str, typer.Option(help="SHA-256 ID agreed privately with the requester.")
    ],
    out: Out,
    max_chi: Annotated[int, typer.Option(min=1, max=PAY_LIMIT)] = PAY_LIMIT,
):
    """Check one sponsored payment locally and prepare an unsigned fee-payer proposal."""
    request = open_request(path, key_file, request_id)
    request.ready()
    if request.chi > max_chi:
        raise WalletError("sponsor_fee_limit", "The request exceeds your fee ceiling.")
    payer = resolve_address(ctx, sender)
    if payer != request.sponsor:
        raise WalletError("wrong_sponsor", "The request belongs to another public fee payer.")

    async def prepare():
        node = ctx.obj.node()
        network = await node.identity()
        if network != request.network:
            raise WalletError("network_mismatch", "The request belongs to another network.")
        (await current_private_fee_limit(node, network)).check(request.chi)
        scope, history = await finalized_history(node, network, ctx.obj.store)
        if scope["pool_id"] != request.pool_id:
            raise WalletError("pool_mismatch", "The private pool changed.")
        check_payment(request, scope, history)
        (await read_public_xian(node, payer)).require(request.chi)
        request.ready()
        plan = await prepare_call(
            node,
            ctx.obj.store,
            payer,
            NATIVE_POOL,
            "pay",
            {"record": request.record},
            request.chi,
            300,
            pool_id=request.pool_id,
            expected_network=network,
        )
        request.ready()
        return plan.model_copy(update={"expires_at": min(plan.expires_at, request.expires_at)})

    plan = asyncio.run(prepare())
    write_new(out, plan.model_dump_json() + "\n")
    ctx.obj.emit(
        {
            "proposal_file": str(out),
            "proposal_id": plan.proposal_id,
            "request_id": request_id,
            "sender": payer,
            "chi_limit": plan.chi_limit,
            "expires_at": plan.expires_at,
            "warning": "Unsigned. Review before approval. Your fee account will be "
            "public. A competing submission can still cost fees.",
        }
    )
