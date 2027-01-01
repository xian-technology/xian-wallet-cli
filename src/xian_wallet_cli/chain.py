"""Xian RPC and the prepare, submit, and receipt workflow."""

import base64
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import TypeAdapter
from xian_py.exception import (
    AccountError,
    TransportError,
    TxNotFoundError,
    TxTimeoutError,
    XianException,
)
from xian_py.fees import FeePolicy, fee_policy_from_simulation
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
    OPENING,
    AccountAuthority,
    Address,
    Approval,
    Digest,
    Document,
    Network,
    PrivateFeeLimit,
    Proposal,
    WalletError,
    needs_private_fee_policy,
    private_fee_call,
    require_simulatable,
    verify_approval,
)

_ADDRESS = TypeAdapter(Address)


class Finality(Document):
    tx_hash: Digest
    status: Literal["completed", "failed", "pending", "rejected"]
    height: int | None = None
    chi_used: int | None = None
    message: str | None = None


@dataclass(frozen=True)
class Quote:
    chi: int
    policy: FeePolicy


async def public_fee_policy(client: XianAsync, simulation: dict | None = None) -> FeePolicy:
    try:
        return fee_policy_from_simulation(simulation) or await client.get_fee_policy()
    except (XianException, OSError, ValueError, TypeError) as exc:
        raise WalletError(
            "fee_policy_unavailable", "Cannot verify the network fee policy."
        ) from exc


class TransferNetwork(Protocol):
    async def identity(self) -> Network: ...
    async def fee_policy(self) -> dict: ...
    async def state(self, contract: str, variable: str, *keys: object): ...
    async def nonce(self, sender: str) -> int: ...
    async def estimate(self, payload: dict) -> int | Quote: ...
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
        return function in await self.functions(contract)

    async def functions(self, contract: str) -> set[str]:
        """What a contract offers, empty if there is none."""
        async with self.client as client:
            data = await abci_query_async(
                self.url, f"/contract_methods/{contract}", session=client.session
            )
        value = data["result"]["response"]["value"]
        # The node sends one zero byte for a contract that does not exist.
        found = json.loads(base64.b64decode(value or "").strip(b"\0") or "{}")
        return {method["name"] for method in found.get("methods", [])}

    async def nonce(self, sender: str) -> int:
        async with self.client as client:
            return await get_nonce_async(self.url, sender, session=client.session)

    async def estimate(self, payload: dict) -> int | Quote:
        require_simulatable(payload["contract"], payload["function"], payload["kwargs"])
        pool_allowance = private_fee_call(
            payload["contract"], payload["function"], payload["kwargs"]
        )
        if pool_allowance:
            payload = {key: payload[key] for key in ("contract", "function", "kwargs", "sender")}
            _ADDRESS.validate_python(payload["sender"])
        async with self.client as client:
            result = await simulate_tx_async(self.url, payload, session=client.session)
            if type(result.get("status")) is not int or result["status"] != 0:
                raise _refusal(result)
            used = result.get("chi_used")
            if isinstance(used, str) and re.fullmatch(r"0|[1-9][0-9]{0,6}", used):
                used = int(used)
            if type(used) is not int or used < 0 or (pool_allowance and used == 0):
                raise WalletError("simulation_failed", "The node returned an invalid chi estimate.")
            # Private allowances use the separately pinned, paid-only policy.
            if pool_allowance:
                return used
            return Quote(used, await public_fee_policy(client, result))

    async def lookup(self, tx_hash: str) -> Finality | None:
        async with self.client as client:
            try:
                receipt = await client.get_tx(tx_hash)
            except TxNotFoundError:
                return None
        return confirmed_receipt(tx_hash, receipt)

    async def broadcast_private(self, raw: bytes, tx_hash: str) -> None:
        """Submit once. Do not follow redirects or expose response text in errors."""
        try:
            async with self.client as client:
                data = await request_json_async(
                    "POST",
                    f"{self.url}/broadcast_tx_sync",
                    session=client.session,
                    request_kwargs={
                        "data": raw,
                        "headers": {"content-type": "application/octet-stream"},
                        "allow_redirects": False,
                    },
                )
            result = data["result"]
            if result["hash"].upper() != tx_hash or type(result["code"]) is not int:
                raise ValueError
        except (
            XianException,
            OSError,
            TimeoutError,
            KeyError,
            TypeError,
            AttributeError,
            ValueError,
        ) as exc:
            raise WalletError(
                "private_fee_unknown", "Check the saved hash and sync before retrying."
            ) from exc
        if result["code"] != 0:
            raise WalletError(
                "private_fee_refused",
                "Admission refused. Check the saved hash and sync before retrying.",
            )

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


EVENTS_PER_PAGE, MAX_EVENT_PAGES = 1_000, 20


async def matching_events(client, contract: str, event: str, filters: dict) -> tuple[list, bool]:
    """The indexed events, the oldest first, and whether these are all of them."""
    events, after = [], 0
    try:
        for _ in range(MAX_EVENT_PAGES):
            page = await client.event_page(
                contract, event, filters=filters, limit=EVENTS_PER_PAGE, after_id=after
            )
            events += page.items
            if not page.full:
                return events, True
            after = page.scanned_id
    except XianException:
        pass
    return events, False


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
    if record is None and version == 1:
        return None
    return AccountAuthority(network=network, sender=sender, policy=policy, record=record)


async def signing_state(node_factory, plan: Proposal, trusted=None) -> dict:
    """What a signer has to know from the network: its fee limit, and the keys of the sender.

    Without an answer about the keys, an account signs as for its first transaction. A wrong
    answer can only make the network refuse the transaction: the keys come from the vault."""
    fee_limit = await signing_fee_limit(node_factory, plan)
    if trusted is not None:
        return {"fee_limit": fee_limit, "authority": trusted}
    node = node_factory()
    try:
        same = await node.identity() == plan.network
    except WalletError, XianException, OSError:
        same = False
    authority = None
    if same:
        try:
            authority = await current_authority(node, plan.network, plan.sender)
        except XianException, OSError:
            pass
    return {"fee_limit": fee_limit, "authority": authority}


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
    if approval.version == OPENING and (authority is None or authority.policy["version"] != 2):
        raise WalletError("not_here", str(AccountError("not_here")))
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
