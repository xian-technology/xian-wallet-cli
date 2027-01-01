"""Versioned approval documents and their exact Xian transaction."""

import base64
import binascii
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    StringConstraints,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)
from xian_py.exception import AccountError
from xian_py.fees import FeePolicy
from xian_py.transaction import (
    PreparedTransaction,
    canonical_json,
    create_tx,
    normalize_transaction_payload,
    prepare_transaction,
)
from xian_py.wallet import Wallet, verify_msg

Address = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[A-F0-9]{64}$")]
Signature = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{128}$")]
UInt = Annotated[int, Field(ge=0, le=2**53 - 1)]
Timestamp = Annotated[int, Field(ge=0, le=253_402_300_799)]
MAX_TTL = 3600
Contract = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$")]
Function = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]


class WalletError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Document(BaseModel):
    MAX_BYTES: ClassVar[int] = 16_384  # of a file
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Network(Document):
    chain_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,49}$")]
    first_block_hash: Digest


def hybrid_sdk():
    try:
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey  # noqa: F401
        from xian_py import hybrid
        from xian_py.hybrid import committed_policy_version, verify_wallet_approval  # noqa: F401

        hybrid.backend()
        return hybrid
    except ImportError as exc:
        raise WalletError(
            "hybrid_sdk_required",
            "Install the wallet with its required xian-tech-py[hybrid] dependencies.",
        ) from exc


class AccountAuthority(Document):
    """Public committed account state from the owner's independently trusted node.

    Without a record, the account has not sent anything on this strict network yet."""

    network: Network
    sender: Address
    policy: dict
    record: dict | None

    @model_validator(mode="after")
    def validate_authority(self):
        sdk = hybrid_sdk()
        if self.record is not None:
            sdk.AccountRecord.from_dict(self.record)
        if sdk.committed_policy_version(self.policy) != 2 and self.record is None:
            raise ValueError("the account has no record")
        return self

    def check(self, plan):
        if self.network != plan.network or self.sender != plan.sender:
            raise WalletError(
                "authority_mismatch",
                "The trusted account authority belongs to another network or sender.",
            )


def exact_amount(value: str) -> str:
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,63})(?:\.[0-9]{1,30})?", value):
        raise WalletError("invalid_amount", "Use a plain decimal with up to 30 fractional digits.")
    amount = value.rstrip("0").rstrip(".") if "." in value else value
    if amount == "0":
        raise WalletError("invalid_amount", "Transfer amount must be greater than zero.")
    return amount


def transfer_call(sender: str, recipient: str, amount: str, nonce: int) -> dict:
    return {
        "sender": sender,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"amount": {"__fixed__": amount}, "to": recipient},
        "nonce": nonce,
    }


class ProposalBase(Document):
    # Local display context only. Never read a fee quote from an approval file.
    _fee_policy: FeePolicy | None = PrivateAttr(default=None)

    network: Network
    sender: Address
    nonce: UInt
    chi_estimate: UInt
    chi_limit: UInt
    created_at: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def check_limits(self):
        if self.chi_limit < max(1, self.chi_estimate):
            raise ValueError("chi limit must cover the simulated cost")
        if not 0 < self.expires_at - self.created_at <= MAX_TTL:
            raise ValueError("invalid proposal lifetime")
        return self

    @property
    def proposal_id(self) -> str:
        return hashlib.sha256(canonical_json(self.model_dump()).encode()).hexdigest().upper()

    def require_unexpired(self, now: int) -> None:
        if now >= self.expires_at:
            raise WalletError("proposal_expired", "This proposal has expired.")

    def wire_payload(self, call: dict) -> dict:
        return normalize_transaction_payload(
            {
                **call,
                "chain_id": self.network.chain_id,
                "chi_supplied": self.chi_limit,
            }
        )

    @property
    def approval_message(self) -> str:
        return f"Xian wallet transfer approval v1\n{self.proposal_id}"


class Plan(ProposalBase):
    version: Literal["xian-wallet-transfer-v1"] = "xian-wallet-transfer-v1"
    recipient: Address
    amount: str

    @field_validator("amount")
    @classmethod
    def canonical_amount(cls, value: str) -> str:
        if exact_amount(value) != value:
            raise ValueError("amount must be in canonical decimal form")
        return value

    @property
    def payload(self) -> dict:
        return self.wire_payload(
            transfer_call(self.sender, self.recipient, self.amount, self.nonce)
        )


NATIVE_POOL = "con_native_shielded_pool"
MAX_NOTE_ATOMS = 2**63 - 1
MATRICT_OPERATIONS = {"deposit", "pay", "withdraw"}
# Strict account signatures cover at most 131072 canonical payload bytes.
MAX_PRIVATE_PAYLOAD = 131_072
MAX_PROPOSAL_FILE = MAX_PRIVATE_PAYLOAD + 4096


def native_pool_operation(contract, function):
    return contract == NATIVE_POOL and function in MATRICT_OPERATIONS


def private_fee_call(contract, function, kwargs):
    return native_pool_operation(contract, function) or (
        contract == "currency" and function == "approve" and kwargs.get("to") == NATIVE_POOL
    )


@dataclass(frozen=True)
class PrivateFeeLimit:
    network: Network
    max_tx_chi: int

    @classmethod
    def from_committed(cls, network, state):
        if (
            not isinstance(state, dict)
            or set(state) != {"tx_fee_mode", "max_tx_chi", "max_block_chi"}
            or state["tx_fee_mode"] != "paid_metered"
            or type(state["max_tx_chi"]) is not int
            or type(state["max_block_chi"]) is not int
            or not 1 <= state["max_tx_chi"] <= state["max_block_chi"] <= 10_000_000
            or state["max_tx_chi"] > 1_000_000  # Current VM ceiling.
        ):
            raise WalletError(
                "invalid_fee_policy", "Private XIAN requires a valid committed paid fee policy."
            )
        return cls(network, state["max_tx_chi"])

    def check(self, chi_limit):
        require_private_cap(chi_limit)
        if chi_limit > self.max_tx_chi:
            raise WalletError(
                "chi_limit_too_high",
                f"The selected chain's fee policy allows at most {self.max_tx_chi} chi.",
            )


def atom_amount(value, *, zero=False):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,8})?", value
    ):
        raise WalletError(
            "invalid_amount", "Enter a XIAN amount like 2.5, with at most eight decimal places."
        )
    whole, _, fraction = value.partition(".")
    atoms = int(whole + fraction.ljust(8, "0"))
    if not (0 if zero else 1) <= atoms <= MAX_NOTE_ATOMS:
        raise WalletError("invalid_amount", "Choose an amount within the native pool range.")
    return str(atoms)


def xian_value(atoms) -> str:
    whole, fraction = divmod(int(atoms), 100_000_000)
    return f"{whole}.{fraction:08d}".rstrip("0").rstrip(".") if fraction else str(whole)


def require_simulatable(contract, function, kwargs):
    if native_pool_operation(contract, function):
        raise WalletError(
            "private_simulation_forbidden",
            "A prepared private XIAN record can be relayed. Keep it local until approval.",
        )
    if private_fee_call(contract, function, kwargs):
        amount = kwargs.get("amount")
        if set(kwargs) != {"to", "amount"} or (
            isinstance(amount, dict) and set(amount) != {"__fixed__"}
        ):
            raise WalletError(
                "invalid_pool_allowance",
                "Simulate only a public allowance with an exact XIAN amount.",
            )
        amount = amount["__fixed__"] if isinstance(amount, dict) else amount
        atom_amount(str(amount) if type(amount) is int else amount, zero=True)


def require_private_cap(chi_limit):
    if type(chi_limit) is not int or not 1 <= chi_limit <= 2**53 - 1:
        raise WalletError(
            "private_fee_cap_required",
            "Choose --chi-limit for this private proposal. Its record stays local until approval.",
        )


def native_pool_call(contract, function, kwargs) -> bool:
    return (
        native_pool_operation(contract, function)
        and set(kwargs) == {"record"}
        and isinstance(kwargs["record"], str)
    )


def exact_call_kwargs(contract, function, kwargs):
    check_exact_numbers(kwargs)
    wire = normalize_transaction_payload({"kwargs": kwargs})["kwargs"]
    size = len(canonical_json(wire).encode())
    if native_pool_call(contract, function, wire):
        if size > MAX_PRIVATE_PAYLOAD:
            raise ValueError("private pool record exceeds the strict payload limit")
        try:
            record = base64.b64decode(wire["record"], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("private pool record must use canonical base64") from exc
        if not record or base64.b64encode(record).decode() != wire["record"]:
            raise ValueError("private pool record must use canonical base64")
    elif size > 10_000:
        raise ValueError("transaction arguments exceed 10 KiB")
    return wire


class CallPlan(ProposalBase):
    version: Literal["xian-wallet-call-v1"] = "xian-wallet-call-v1"
    contract: Contract
    function: Function
    kwargs: dict[str, JsonValue]

    @field_validator("kwargs")
    @classmethod
    def validate_kwargs(cls, kwargs, info: ValidationInfo):
        return exact_call_kwargs(info.data.get("contract"), info.data.get("function"), kwargs)

    @property
    def payload(self) -> dict:
        return self.wire_payload(
            {
                "sender": self.sender,
                "contract": self.contract,
                "function": self.function,
                "kwargs": self.kwargs,
                "nonce": self.nonce,
            }
        )

    @property
    def approval_message(self) -> str:
        return f"Xian wallet contract approval v1\n{self.proposal_id}"


class PrivatePlan(CallPlan):
    """The proposal ID binds the externally supplied genesis pool identifier."""

    version: Literal["xian-wallet-matrict-v1"] = "xian-wallet-matrict-v1"
    pool_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def check_pool(self):
        if not native_pool_call(self.contract, self.function, self.kwargs):
            raise ValueError("expected a native private XIAN record")
        if len(canonical_json(self.payload).encode()) > MAX_PRIVATE_PAYLOAD:
            raise ValueError("canonical native pool payload exceeds the hybrid signing limit")
        return self

    @cached_property
    def public_record(self):
        from .matrict import inspect_record

        scope = {"chain_id": self.network.chain_id, "pool": self.contract, "pool_id": self.pool_id}
        return inspect_record(scope, self.function, self.kwargs["record"])


class UnsignedPayload(Document):
    chain_id: str
    sender: Address
    nonce: UInt
    contract: Contract
    function: Function
    kwargs: dict[str, JsonValue]
    chi_supplied: UInt


Proposal = Plan | CallPlan | PrivatePlan
PROPOSAL = TypeAdapter(Annotated[Proposal, Field(discriminator="version")])


def needs_private_fee_policy(plan: Proposal):
    return isinstance(plan, CallPlan) and private_fee_call(
        plan.contract, plan.function, plan.kwargs
    )


def check_private_plan_fee(plan, fee_limit: PrivateFeeLimit | None):
    if needs_private_fee_policy(plan):
        if plan.contract == "currency":
            require_simulatable(plan.contract, plan.function, plan.kwargs)
        if fee_limit is None or fee_limit.network != plan.network:
            raise WalletError(
                "fee_policy_required",
                "Select the proposal network and read its committed fee policy.",
            )
        fee_limit.check(plan.chi_limit)


def check_exact_numbers(value) -> None:
    if isinstance(value, float):
        raise WalletError("inexact_number", 'Use {"__fixed__":"1.25"} for fractional arguments.')
    if isinstance(value, dict):
        for child in value.values():
            check_exact_numbers(child)
    if isinstance(value, list):
        for child in value:
            check_exact_numbers(child)


def parse_proposal(raw: bytes) -> Proposal:
    if len(raw) > MAX_PROPOSAL_FILE:
        raise WalletError("invalid_document", "The wallet proposal exceeds the private pool limit.")
    plan = PROPOSAL.validate_json(raw)
    if len(raw) > 16_384 and not (
        isinstance(plan, CallPlan) and native_pool_call(plan.contract, plan.function, plan.kwargs)
    ):
        raise WalletError("invalid_document", "The wallet proposal exceeds 16 KiB.")
    return plan


def read_proposal(path) -> Proposal:
    with path.open("rb") as stream:
        proposal = parse_proposal(stream.read(MAX_PROPOSAL_FILE + 1))
        if isinstance(proposal, CallPlan) and native_pool_operation(
            proposal.contract, proposal.function
        ):
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise WalletError(
                    "unsafe_proposal",
                    "Keep the relayable private proposal in an owner-only file (0600).",
                )
        return proposal


def read_arguments(path) -> dict:
    def reject_number(_):
        raise WalletError("inexact_number", 'Use {"__fixed__":"1.25"} for fractional arguments.')

    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise WalletError("duplicate_argument", "Argument JSON contains a duplicate key.")
        return result

    try:
        with path.open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) > 16_384:
            raise WalletError("invalid_arguments", "Argument file exceeds 16 KiB.")
        value = json.loads(
            raw,
            parse_float=reject_number,
            parse_constant=reject_number,
            object_pairs_hook=unique_keys,
        )
    except (ValueError, RecursionError) as exc:
        raise WalletError("invalid_arguments", "Use valid JSON for contract arguments.") from exc
    if not isinstance(value, dict):
        raise WalletError("invalid_arguments", "Contract arguments must be a JSON object.")
    return value


LEGACY = "xian-wallet-approval-v1"
HYBRID = "xian-wallet-hybrid-approval-v1"
# For the first transactions of an account. They carry its public keys.
OPENING = "xian-wallet-opening-approval-v1"


class Approval(Document):
    MAX_BYTES: ClassVar[int] = 32_768

    version: Literal[
        "xian-wallet-approval-v1",
        "xian-wallet-hybrid-approval-v1",
        "xian-wallet-opening-approval-v1",
    ] = LEGACY
    proposal_id: Digest
    approval_signature: str
    transaction_signature: str
    tx_hash: Digest
    record: dict | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_signatures(self):
        # Fixed component sizes keep the combined approval below its file limit.
        size = 128
        if self.version != LEGACY:
            sdk = hybrid_sdk()
            from xian_accounts.hybrid import AUTH_BYTES

            size = AUTH_BYTES * 2
            if self.version == OPENING:
                sdk.AccountRecord.from_dict(self.record)
        if self.version != OPENING and self.record is not None:
            raise ValueError("only a first transaction carries the keys")
        for signature in (self.approval_signature, self.transaction_signature):
            if len(signature) != size or re.fullmatch("[0-9a-f]+", signature) is None:
                raise ValueError("invalid approval signature encoding")
        return self


def active_signer_for(plan, wallet, authority):
    authority.check(plan)
    if isinstance(wallet, Wallet):
        raise WalletError(
            "upgrade_required",
            "This network needs new keys for this address. Protect it once with account upgrade, "
            "or add the keys that it already has with account add-keys.",
        )
    if (
        not isinstance(wallet, hybrid_sdk().HybridWallet)
        or wallet.chain_id != plan.network.chain_id
        or wallet.public_key != plan.sender
    ):
        raise WalletError(
            "authority_mismatch", "The active backup belongs to a different sender or chain."
        )
    try:
        if wallet.policy_version == 2 == authority.policy["version"]:
            return wallet.for_record(authority.record)
        return wallet.with_committed_policy(authority.policy, authority.record)
    except AccountError as exc:
        raise WalletError(
            exc.code, f"{exc} Take its keys into the vault with account add-keys."
        ) from exc
    except ValueError as exc:
        raise WalletError(
            "authority_mismatch", "The active backup differs from the current trusted authority."
        ) from exc


def sign_plan(
    plan: Proposal,
    wallet: Wallet,
    now: int,
    *,
    authority: AccountAuthority | None = None,
    fee_limit: PrivateFeeLimit | None = None,
) -> Approval:
    plan.require_unexpired(now)
    check_private_plan_fee(plan, fee_limit)
    if isinstance(plan, PrivatePlan):
        _ = plan.public_record
    elif isinstance(plan, CallPlan) and native_pool_operation(plan.contract, plan.function):
        raise WalletError("pool_scope_required", "Prepare native pool calls with shielded prepare.")
    if wallet.public_key != plan.sender:
        raise WalletError("wrong_signer", "The signing key does not match the sender.")
    if authority is not None:
        wallet = active_signer_for(plan, wallet, authority)
    if not isinstance(wallet, Wallet):
        # Without an answer of the network, the first transaction's form always works.
        transaction = create_tx(plan.payload, wallet)
        auth = transaction["metadata"]["auth"]
        return Approval(
            version=OPENING if "record" in auth else HYBRID,
            proposal_id=plan.proposal_id,
            approval_signature=wallet.sign_approval(plan.proposal_id),
            transaction_signature=auth["signature"],
            tx_hash=prepare_transaction(transaction).tx_hash,
            record=auth.get("record"),
        )
    transaction = create_tx(plan.payload, wallet)
    return Approval(
        proposal_id=plan.proposal_id,
        approval_signature=wallet.sign_msg(plan.approval_message),
        transaction_signature=transaction["metadata"]["signature"],
        tx_hash=prepare_transaction(transaction).tx_hash,
    )


def _approved_record(plan, approval, authority):
    """The keys that must have signed: those of the network, or for a first transaction its own."""
    if authority is not None:
        authority.check(plan)
    if approval.version == OPENING:
        sdk = hybrid_sdk()
        record = sdk.AccountRecord.from_dict(approval.record)
        if record.epoch != 0 or sdk.account_address(record) != plan.sender:
            raise WalletError("invalid_approval", "These keys do not belong to the sender.")
        if authority is not None and authority.record not in (None, record.to_dict()):
            raise WalletError("stale_authority", "The keys of this account were replaced.")
        return record
    if approval.version != HYBRID:
        raise WalletError(
            "invalid_approval", "The current account authority requires a hybrid approval."
        )
    if authority.record is None:
        raise WalletError(
            "missing_authority", "The network does not have the keys of this account."
        )
    return hybrid_sdk().AccountRecord.from_dict(authority.record)


def _hybrid_metadata(plan, approval, authority):
    sdk = hybrid_sdk()
    current = _approved_record(plan, approval, authority)
    opening = approval.version == OPENING
    if not sdk.verify_wallet_approval(current, plan.proposal_id, approval.approval_signature):
        raise WalletError("invalid_approval", "The hybrid proposal signature failed verification.")
    if not sdk.verify(
        current.active,
        current.epoch,
        canonical_json(plan.payload).encode(),
        bytes.fromhex(approval.transaction_signature),
        role="opening" if opening else "transaction",
    ):
        raise WalletError(
            "invalid_approval", "The hybrid transaction signature failed verification."
        )
    if opening:
        auth = {"scheme": sdk.OPENING_SCHEME, "record": current.to_dict()}
    else:
        auth = {"scheme": sdk.SCHEME}
    strict = opening or authority.policy["version"] == 2
    return {
        "tx_format": "xian_account_v2" if strict else sdk.TX_FORMAT,
        "auth": {**auth, "signature": approval.transaction_signature},
    }


def verify_approval(
    plan: Proposal, approval: Approval, *, authority: AccountAuthority | None = None
) -> PreparedTransaction:
    if approval.proposal_id != plan.proposal_id:
        raise WalletError("approval_mismatch", "The approval covers a different proposal.")
    payload = plan.payload
    if authority is not None or approval.version == OPENING:
        metadata = _hybrid_metadata(plan, approval, authority)
    else:
        if approval.version != LEGACY:
            raise WalletError(
                "missing_authority",
                "Hybrid approval verification requires a trusted current record.",
            )
        if not verify_msg(plan.sender, plan.approval_message, approval.approval_signature):
            raise WalletError("invalid_approval", "The proposal approval signature is invalid.")
        if not verify_msg(plan.sender, canonical_json(payload), approval.transaction_signature):
            raise WalletError("invalid_approval", "The transaction signature is invalid.")
        metadata = {"signature": approval.transaction_signature}
    prepared = prepare_transaction({"payload": payload, "metadata": metadata})
    if prepared.tx_hash != approval.tx_hash:
        raise WalletError("invalid_approval", "The transaction hash does not match the approval.")
    return prepared
