"""Xian RPC and the prepare, submit, and receipt workflow."""

import base64
import json
import re
from datetime import UTC, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import TypeAdapter
from xian_py import chi_to_supply
from xian_py.chi import CHI_ESTIMATE_MARGIN
from xian_py.exception import TransportError, TxNotFoundError, TxTimeoutError, XianException
from xian_py.models import TransactionReceipt
from xian_py.transaction import (
    PreparedTransaction,
    abci_query_async,
    broadcast_tx_wait_async,
    classify_broadcast_response,
    get_block_async,
    get_nonce_async,
    request_json_async,
    simulate_tx_async,
)
from xian_py.xian_async import XianAsync
from xian_runtime_types.encoding import decode_wire_numbers

from .domain import (
    AccountAuthority,
    Address,
    Approval,
    CallPlan,
    Contract,
    Digest,
    Document,
    Function,
    Network,
    Plan,
    PrivateFeeLimit,
    PrivatePlan,
    Proposal,
    UnsignedPayload,
    WalletError,
    exact_amount,
    exact_call_kwargs,
    native_pool_operation,
    needs_private_fee_policy,
    private_fee_call,
    require_private_cap,
    require_simulatable,
    transfer_call,
    verify_approval,
)

_ADDRESS = TypeAdapter(Address)


class Finality(Document):
    tx_hash: Digest
    status: Literal["completed", "failed", "pending", "rejected"]
    height: int | None = None
    chi_used: int | None = None
    message: str | None = None


class TransferNetwork(Protocol):
    async def identity(self) -> Network: ...
    async def fee_policy(self) -> dict: ...
    async def state(self, contract: str, variable: str, *keys: object): ...
    async def nonce(self, sender: str) -> int: ...
    async def estimate(self, payload: dict) -> int: ...
    async def lookup(self, tx_hash: str) -> Finality | None: ...
    async def broadcast(self, transaction: PreparedTransaction) -> str | None: ...
    async def wait(self, tx_hash: str, seconds: float) -> Finality | None: ...


def now() -> int:
    return int(datetime.now(UTC).timestamp())


def rpc_url(url: str, *, allow_https: bool = False) -> str:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and (
                parts.hostname in ("127.0.0.1", "::1", "localhost")
                or (allow_https and parts.scheme == "https" and parts.hostname)
            )
            and parts.port != 0
            and not any((parts.username, parts.password, parts.query, parts.fragment))
            and parts.path in ("", "/")
        ):
            return url.rstrip("/")
    except ValueError as exc:
        raise WalletError("invalid_rpc", "Use a loopback node RPC URL.") from exc
    raise WalletError("invalid_rpc", "Use a loopback node RPC URL.")


def committed_height(value: object) -> int | None:
    """RPC heights are positive u64 values, sent as integers or decimal strings."""
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,20}", text):
        return None
    height = int(text)
    return height if 0 < height < 2**64 else None


def confirmed_receipt(tx_hash: str, receipt: TransactionReceipt) -> Finality:
    result = receipt.raw.get("result", {})
    height = committed_height(result.get("height"))
    execution = result.get("tx_result")
    code = execution.get("code") if isinstance(execution, dict) else None
    if (
        receipt.tx_hash != tx_hash
        or height is None
        or type(code) is not int
        or not 0 <= code < 2**32
        or receipt.success != (code == 0)
    ):
        raise WalletError("invalid_receipt", "The node returned an inconsistent receipt.")
    return Finality(
        tx_hash=tx_hash,
        status="completed" if receipt.success else "failed",
        height=height,
        chi_used=receipt.chi_used,
        message=str(receipt.message) if receipt.message else None,
    )


def indexed_amount_text(value: object) -> str:
    # The SDK decodes JSONB event data into a mapping with its numeric tags intact.
    return str(decode_wire_numbers(value) if isinstance(value, dict) else value)


def _refusal(result: dict) -> WalletError:
    """What a contract says when it refuses, without the Python around it."""
    text = str(result.get("result") or "Simulation failed.")
    bare = re.fullmatch(r"\w+\((['\"])(.+)\1,?\)", text, re.DOTALL)
    return WalletError("simulation_failed", bare[2] if bare else text)


class Rpc:
    def __init__(self, url: str, *, expected: Network | None = None):
        self.url = rpc_url(url, allow_https=expected is not None)
        self.expected = expected
        self.client = XianAsync(self.url)

    async def identity(self) -> Network:
        async with self.client as client:
            status = await client.get_node_status()
            if status.catching_up is not False or not status.network:
                raise WalletError("node_not_ready", "The node has not reported a synced chain.")
            block = await get_block_async(self.url, 1, session=client.session)
        result = block.get("result", {})
        if result.get("block", {}).get("header", {}).get("chain_id") != status.network:
            raise WalletError("network_unverified", "The node could not supply its first block.")
        observed = Network(chain_id=status.network, first_block_hash=result["block_id"]["hash"])
        if self.expected is not None and observed != self.expected:
            raise WalletError("network_mismatch", "RPC does not match the saved network identity.")
        return observed

    async def fee_policy(self) -> dict:
        async with self.client as client:
            data = await abci_query_async(self.url, "/get/__fee_policy", session=client.session)
        try:
            response = data["result"]["response"]
            if (
                response["info"] != "dict"
                or base64.b64decode(response["key"], validate=True) != b"__fee_policy"
                or committed_height(response["height"]) is None
            ):
                raise ValueError
            return json.loads(
                base64.b64decode(response["value"], validate=True),
                object_pairs_hook=fee_policy_fields,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise WalletError(
                "invalid_fee_policy", "The node returned an invalid committed fee policy."
            ) from exc

    async def matrict_page(self, path: str) -> dict:
        async with self.client as client:
            data = await abci_query_async(self.url, path, session=client.session)
        response = data["result"]["response"]
        try:
            page = json.loads(base64.b64decode(response["value"], validate=True))
            if not isinstance(page, dict) or str(page.get("height")) != str(response["height"]):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise WalletError(
                "invalid_pool_history", "The node returned an invalid pool page."
            ) from exc
        return page

    async def matrict_commit(self, height: int) -> dict:
        async with self.client as client:
            reply = await request_json_async(
                "GET", f"{self.url}/commit?height={height}", session=client.session
            )
        if "error" in reply:
            return {}
        return reply.get("result", {}).get("signed_header", {})

    async def balance(self, address: str, contract: str = "currency") -> str:
        if self.expected is not None:
            await self.identity()
        async with self.client as client:
            return str(
                await client.get_balance(_ADDRESS.validate_python(address), contract=contract)
            )

    async def call(self, contract: str, function: str, kwargs: dict, *, sender: str | None = None):
        require_simulatable(contract, function, kwargs)
        if self.expected is not None:
            await self.identity()
        async with self.client as client:
            if sender is None:
                return await client.call(contract, function, kwargs)
            payload = {
                "contract": contract,
                "function": function,
                "kwargs": kwargs,
                "sender": sender,
            }
            result = await simulate_tx_async(self.url, payload, session=client.session)
        if result.get("status") != 0:
            raise _refusal(result)
        return result.get("result")

    async def state(self, contract: str, variable: str, *keys: object):
        if self.expected is not None:
            await self.identity()
        async with self.client as client:
            return await client.get_state(contract, variable, *keys)

    async def incoming(self, address: str, contract: str, limit: int, offset: int) -> dict:
        if self.expected is not None:
            await self.identity()
        async with self.client as client:
            indexer = await client.get_bds_status()
            if indexer.indexed_height is None:
                raise WalletError("indexer_unavailable", "Incoming history requires a BDS index.")
            events = await client.list_events(contract, "Transfer", limit=limit, offset=offset)
        return {
            "indexed_height": indexer.indexed_height,
            "next_offset": offset + len(events) if len(events) == limit else None,
            "incoming": [
                {
                    "tx_hash": item.tx_hash,
                    "height": item.block_height,
                    "event_id": item.id,
                    "from": item.data_indexed.get("from"),
                    "to": address,
                    "amount": indexed_amount_text((item.data or {}).get("amount")),
                    "asset": contract,
                }
                for item in events
                if (item.data_indexed or {}).get("to") == address
            ],
        }

    async def has_function(self, contract: str, function: str) -> bool:
        async with self.client as client:
            data = await abci_query_async(
                self.url, f"/contract_methods/{contract}", session=client.session
            )
        value = data["result"]["response"]["value"]
        # The node sends one zero byte for a contract that does not exist.
        found = json.loads(base64.b64decode(value or "").strip(b"\0") or "{}")
        return any(method["name"] == function for method in found.get("methods", []))

    async def nonce(self, sender: str) -> int:
        async with self.client as client:
            return await get_nonce_async(self.url, sender, session=client.session)

    async def estimate(self, payload: dict) -> int:
        require_simulatable(payload["contract"], payload["function"], payload["kwargs"])
        pool_allowance = private_fee_call(
            payload["contract"], payload["function"], payload["kwargs"]
        )
        if pool_allowance:
            payload = {key: payload[key] for key in ("contract", "function", "kwargs", "sender")}
            _ADDRESS.validate_python(payload["sender"])
        async with self.client as client:
            result = await simulate_tx_async(self.url, payload, session=client.session)
        if result.get("status") != 0 or (pool_allowance and type(result["status"]) is not int):
            raise _refusal(result)
        if pool_allowance:
            used = result.get("chi_used")
            if (
                isinstance(used, str)
                and used.isascii()
                and used.isdecimal()
                and len(used) <= 7
                and str(int(used)) == used
            ):
                used = int(used)
            if type(used) is not int or used < 1:
                raise WalletError(
                    "simulation_failed", "The node returned an invalid public allowance estimate."
                )
            return used
        return int(result["chi_used"])

    async def lookup(self, tx_hash: str) -> Finality | None:
        async with self.client as client:
            try:
                receipt = await client.get_tx(tx_hash)
            except TxNotFoundError:
                return None
        return confirmed_receipt(tx_hash, receipt)

    async def broadcast(self, transaction: PreparedTransaction) -> str | None:
        async with self.client as client:
            response = await broadcast_tx_wait_async(self.url, transaction, session=client.session)
        outcome = classify_broadcast_response(response)
        if not outcome.submitted or outcome.admission == "rejected":
            return str(outcome.message or "The node rejected the transaction at admission.")
        return None

    async def wait(self, tx_hash: str, seconds: float) -> Finality | None:
        if self.expected is not None:
            await self.identity()
        async with self.client as client:
            try:
                receipt = await client.wait_for_tx(tx_hash, timeout_seconds=seconds)
            except TransportError, TxTimeoutError, TxNotFoundError:
                return None
        return confirmed_receipt(tx_hash, receipt)


async def prepare_transfer(
    rpc: TransferNetwork, sender: str, recipient: str, amount: str, chi_limit: int | None, ttl: int
) -> Plan:
    sender = _ADDRESS.validate_python(sender.strip().lower())
    recipient = _ADDRESS.validate_python(recipient.strip().lower())
    amount = exact_amount(amount.strip())
    network = await rpc.identity()
    nonce = await rpc.nonce(sender)
    call = transfer_call(sender, recipient, amount, nonce)
    limits = await estimate_limits(rpc, network, call, chi_limit, ttl)
    return Plan(
        network=network, sender=sender, recipient=recipient, amount=amount, nonce=nonce, **limits
    )


async def prepare_call(
    rpc: TransferNetwork,
    sender: str,
    contract: str,
    function: str,
    kwargs: dict,
    chi_limit: int | None,
    ttl: int,
    *,
    pool_id: str | None = None,
) -> CallPlan:
    sender = _ADDRESS.validate_python(sender.strip().lower())
    contract = TypeAdapter(Contract).validate_python(contract)
    function = TypeAdapter(Function).validate_python(function)
    kwargs = exact_call_kwargs(contract, function, kwargs)
    network = await rpc.identity()
    nonce = await rpc.nonce(sender)
    call = dict(sender=sender, nonce=nonce, contract=contract, function=function, kwargs=kwargs)
    if native_pool_operation(contract, function):
        if pool_id is None:
            raise WalletError("pool_scope_required", "Use the owner's private wallet workflow.")
        require_private_cap(chi_limit)
        (await current_private_fee_limit(rpc, network)).check(chi_limit)
        created = now()
        # A local 0 marker means the prepared record has never been sent for simulation.
        return PrivatePlan(
            network=network,
            pool_id=pool_id,
            **call,
            chi_limit=chi_limit,
            chi_estimate=0,
            created_at=created,
            expires_at=created + ttl,
        )
    return CallPlan(
        network=network, **call, **await estimate_limits(rpc, network, call, chi_limit, ttl)
    )


async def prepare_payload(rpc: TransferNetwork, payload: UnsignedPayload) -> CallPlan:
    network = await rpc.identity()
    if payload.chain_id != network.chain_id:
        raise WalletError("network_mismatch", "The unsigned transaction is for a different chain.")
    nonce = await rpc.nonce(payload.sender)
    if nonce != payload.nonce:
        raise WalletError(
            "nonce_changed", "The unsigned transaction's nonce is no longer available."
        )
    call = payload.model_dump(exclude={"chain_id", "chi_supplied"})
    limits = await estimate_limits(rpc, network, call, payload.chi_supplied, 300)
    return CallPlan(network=network, **call, **limits)


def fee_policy_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fee policy field.")
    return fields


async def current_private_fee_limit(rpc, network: Network) -> PrivateFeeLimit:
    try:
        if await rpc.identity() != network:
            raise WalletError("network_mismatch", "The fee policy RPC is on a different network.")
        state = await rpc.fee_policy()
        if await rpc.identity() != network:
            raise WalletError(
                "network_mismatch", "The network changed while reading its fee policy."
            )
    except (XianException, OSError, KeyError) as exc:
        raise WalletError(
            "fee_policy_unavailable", "Cannot read the selected network's committed fee policy."
        ) from exc
    return PrivateFeeLimit.from_committed(network, state)


async def signing_fee_limit(node_factory, plan: Proposal) -> PrivateFeeLimit | None:
    if needs_private_fee_policy(plan):
        return await current_private_fee_limit(node_factory(), plan.network)
    return None


async def estimate_limits(
    rpc: TransferNetwork, network: Network, call: dict, chi_limit: int | None, ttl: int
) -> dict:
    require_simulatable(call["contract"], call["function"], call["kwargs"])
    fee_limit = None
    if private_fee_call(call["contract"], call["function"], call["kwargs"]):
        fee_limit = await current_private_fee_limit(rpc, network)
        if chi_limit is not None:
            fee_limit.check(chi_limit)
    estimate = await rpc.estimate(call)
    if fee_limit is not None:
        fee_limit.check(estimate)
        if chi_limit is None:
            chi_limit = min(estimate + CHI_ESTIMATE_MARGIN, fee_limit.max_tx_chi)
    if chi_limit is not None and chi_limit < estimate:
        raise WalletError("chi_limit_too_low", f"Simulation requires {estimate} chi.")
    created_at = now()
    return {
        "chi_estimate": estimate,
        "chi_limit": (
            chi_to_supply(estimate, call["contract"], call["function"])
            if chi_limit is None
            else chi_limit
        ),
        "created_at": created_at,
        "expires_at": created_at + ttl,
    }


async def current_authority(rpc: TransferNetwork, network: Network, sender: str):
    """Trust only committed data supplied by the operator's verifying node."""
    policy = await rpc.state("_accounts", "policy")
    if policy is None:
        return None
    from .domain import hybrid_sdk

    try:
        version = hybrid_sdk().committed_policy_version(policy)
    except ValueError as exc:
        raise WalletError(
            "unknown_policy", "The node returned an unsupported account policy."
        ) from exc
    record = await rpc.state("_accounts", "records", sender)
    if record is None:
        if version == 1:
            return None
        raise WalletError("missing_authority", "This address has no registered hybrid authority.")
    return AccountAuthority(network=network, sender=sender, policy=policy, record=record)


async def submit_transfer(
    rpc: TransferNetwork,
    plan: Proposal,
    approval: Approval,
    wait_seconds: float,
    *,
    on_verified=None,
    on_broadcast=None,
) -> Finality:
    if await rpc.identity() != plan.network:
        raise WalletError(
            "network_mismatch", "The RPC is on a different network than the proposal."
        )
    authority = await current_authority(rpc, plan.network, plan.sender)
    transaction = verify_approval(plan, approval, authority=authority)
    if on_verified is not None:
        on_verified(plan, approval, authority)
    return await submit_prepared(
        rpc, transaction, wait_seconds, plan=plan, on_broadcast=on_broadcast
    )


async def submit_prepared(
    rpc, transaction, wait_seconds, *, plan=None, on_broadcast=None
) -> Finality:
    tx_hash = transaction.tx_hash
    current_receipt = await rpc.lookup(tx_hash)
    if current_receipt is not None:
        return current_receipt
    if plan is not None:
        plan.require_unexpired(now())
    if on_broadcast is not None:
        on_broadcast(tx_hash)
    # From here the network may have the transaction, so every failure means that
    # its outcome is unknown. An error without the hash would invite a second payment.
    try:
        rejection = await rpc.broadcast(transaction)
    except TimeoutError, XianException:
        rejection = None
    try:
        receipt = await rpc.wait(tx_hash, wait_seconds)
    except TimeoutError, XianException, WalletError:
        receipt = None
    if receipt is not None:
        return receipt
    if rejection:
        return Finality(tx_hash=tx_hash, status="rejected", message=rejection)
    return Finality(
        tx_hash=tx_hash,
        status="pending",
        message="No final receipt yet. Look up this hash before creating a new proposal.",
    )
