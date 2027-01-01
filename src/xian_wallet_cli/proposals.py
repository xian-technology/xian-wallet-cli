"""Where every public proposal is made: checked against what may have happened, then simulated."""

from dataclasses import dataclass

from pydantic import TypeAdapter
from xian_py import chi_to_supply
from xian_py.chi import CHI_ESTIMATE_MARGIN, MAX_TX_CHI
from xian_py.fees import FeePolicy

from .activity import require_unrepeated
from .chain import (
    _ADDRESS,
    Quote,
    TransferNetwork,
    current_private_fee_limit,
    now,
    public_fee_policy,
)
from .domain import (
    CallPlan,
    Contract,
    Function,
    Network,
    Plan,
    PrivatePlan,
    UnsignedPayload,
    WalletError,
    exact_amount,
    exact_call_kwargs,
    native_pool_operation,
    private_fee_call,
    require_private_cap,
    require_simulatable,
    transfer_call,
)
from .permissions import decimal_text, units
from .routes import SWAP_CHI_MARGIN, is_swap
from .staking import SHOWN_STEP, Funds, read_amount, xian
from .state import Store

# Written instead of an amount: as much as can be sent.
EVERYTHING = "max"


def check_cap(limit: int, maximum: int, *, minimum: int = 1) -> None:
    if limit > maximum or limit < minimum:
        raise WalletError("invalid_chi_limit", f"Choose a chi limit from 1 to {maximum}.")


@dataclass(frozen=True)
class Maximum:
    amount: str
    funds: Funds | None = None

    def check(self, plan: Plan) -> None:
        # The final amount and nonce can take more bytes than the small simulation.
        if self.funds is None:
            return
        funds = self.funds.quoted(plan._fee_policy)
        if funds.policy != self.funds.policy or (
            units(self.amount) + funds.fee(plan.chi_limit) > units(funds.balance)
        ):
            raise WalletError("fee_changed", "The fee budget changed. Prepare Max again.")


async def everything(
    rpc, sender: str, recipient: str, token: str, chi_limit: int | None
) -> Maximum:
    """Reserve the full chi budget before proposing the remaining XIAN."""
    if token != "currency":
        return Maximum(exact_amount(await rpc.balance(sender, token)))
    async with rpc.client as client:
        balance = read_amount(await client.get_state("currency", "balances", sender) or 0)
    held = units(balance)
    quote = None
    if chi_limit is None:
        sample = decimal_text(min(SHOWN_STEP, held) or SHOWN_STEP)
        quote = await rpc.estimate(transfer_call(sender, recipient, sample, 0))
    if isinstance(quote, Quote):
        policy = quote.policy
    else:
        async with rpc.client as client:
            policy = await public_fee_policy(client)
    funds = Funds(balance, policy)
    cap = policy["max_tx_chi"]
    if chi_limit is None:
        estimate = quote.chi if isinstance(quote, Quote) else quote
        check_cap(estimate, cap, minimum=0)
        # A longer amount can add a chi. Leave room without crossing the cap.
        chi_limit = min(cap, supplied_chi(estimate, "currency", "transfer", cap) + 1)
    check_cap(chi_limit, cap)
    fee = funds.fee(chi_limit)
    step = 1 if policy["tx_fee_mode"] == "free_metered" else SHOWN_STEP
    if held - fee < step:
        raise WalletError(
            "not_enough_xian",
            f"You have {xian(funds.balance)}. "
            f"That does not cover the network fee of {xian(decimal_text(fee))}.",
        )
    return Maximum(decimal_text((held - fee) // step * step), funds)


async def preparation_network(rpc: TransferNetwork, expected: Network | None) -> Network:
    """Check inputs read earlier before sending the proposed call to the simulator."""
    network = await rpc.identity()
    if expected is not None and network != expected:
        raise WalletError("network_mismatch", "The network changed during preparation.")
    return network


async def prepare_transfer(
    rpc: TransferNetwork,
    store: Store,
    sender: str,
    recipient: str,
    amount: str,
    chi_limit: int | None,
    ttl: int,
    *,
    expected_network: Network | None = None,
) -> Plan:
    sender = _ADDRESS.validate_python(sender.strip().lower())
    recipient = _ADDRESS.validate_python(recipient.strip().lower())
    amount = exact_amount(amount.strip())
    network = await preparation_network(rpc, expected_network)
    call = transfer_call(sender, recipient, amount, 0)
    await require_unrepeated(rpc, store, network, call)
    call["nonce"] = nonce = await rpc.nonce(sender)
    limits, policy = await estimate_limits(rpc, network, call, chi_limit, ttl)
    plan = Plan(
        network=network, sender=sender, recipient=recipient, amount=amount, nonce=nonce, **limits
    )
    plan._fee_policy = policy
    return plan


async def prepare_call(
    rpc: TransferNetwork,
    store: Store,
    sender: str,
    contract: str,
    function: str,
    kwargs: dict,
    chi_limit: int | None,
    ttl: int,
    *,
    pool_id: str | None = None,
    expected_network: Network | None = None,
) -> CallPlan:
    sender = _ADDRESS.validate_python(sender.strip().lower())
    contract = TypeAdapter(Contract).validate_python(contract)
    function = TypeAdapter(Function).validate_python(function)
    kwargs = exact_call_kwargs(contract, function, kwargs)
    network = await preparation_network(rpc, expected_network)
    call = dict(sender=sender, contract=contract, function=function, kwargs=kwargs)
    await require_unrepeated(rpc, store, network, call)
    call["nonce"] = await rpc.nonce(sender)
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
    limits, policy = await estimate_limits(rpc, network, call, chi_limit, ttl)
    plan = CallPlan(network=network, **call, **limits)
    plan._fee_policy = policy
    return plan


async def prepare_payload(rpc: TransferNetwork, store: Store, payload: UnsignedPayload) -> CallPlan:
    network = await rpc.identity()
    if payload.chain_id != network.chain_id:
        raise WalletError("network_mismatch", "The unsigned transaction is for a different chain.")
    call = payload.model_dump(exclude={"chain_id", "chi_supplied"})
    await require_unrepeated(rpc, store, network, call)
    nonce = await rpc.nonce(payload.sender)
    if nonce != payload.nonce:
        raise WalletError(
            "nonce_changed", "The unsigned transaction's nonce is no longer available."
        )
    limits, policy = await estimate_limits(rpc, network, call, payload.chi_supplied, 300)
    plan = CallPlan(network=network, **call, **limits)
    plan._fee_policy = policy
    return plan


def supplied_chi(estimate: int, contract: str, function: str, cap: int = MAX_TX_CHI) -> int:
    supplied = chi_to_supply(estimate, contract, function, max_tx_chi=cap)
    if not is_swap(contract, function):
        return supplied
    return max(supplied, min(estimate + SWAP_CHI_MARGIN, cap))


async def estimate_limits(
    rpc: TransferNetwork, network: Network, call: dict, chi_limit: int | None, ttl: int
) -> tuple[dict, FeePolicy | None]:
    require_simulatable(call["contract"], call["function"], call["kwargs"])
    fee_limit = None
    if private_fee_call(call["contract"], call["function"], call["kwargs"]):
        fee_limit = await current_private_fee_limit(rpc, network)
        if chi_limit is not None:
            fee_limit.check(chi_limit)
    quote = await rpc.estimate(call)
    policy = quote.policy if isinstance(quote, Quote) else None
    estimate = quote.chi if isinstance(quote, Quote) else quote
    cap = policy["max_tx_chi"] if policy else MAX_TX_CHI
    if policy:
        check_cap(estimate, cap, minimum=0)
        if chi_limit is not None:
            check_cap(chi_limit, cap)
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
            supplied_chi(estimate, call["contract"], call["function"], cap)
            if chi_limit is None
            else chi_limit
        ),
        "created_at": created_at,
        "expires_at": created_at + ttl,
    }, policy
