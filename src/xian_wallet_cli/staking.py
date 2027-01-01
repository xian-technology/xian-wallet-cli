"""The stake of an account: what the network has, what is possible, and the words for it.

The calls, limits and sentences are those of the other Xian wallets, whose code is `staking*.ts`
in xian-js. Amounts are exact decimal text and `units` makes them whole numbers."""

import asyncio
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import computed_field
from xian_py.exception import XianException
from xian_py.fees import FeePolicy, fee_reservation
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed
from xian_runtime_types.encoding import decode_wire_numbers

from .chain import matching_events, public_fee_policy
from .domain import Address, Document, WalletError, exact_amount
from .permissions import decimal_text, units

STAKING = "validators"
VALIDATORS_PER_PAGE = 25
READS_AT_A_TIME = 8
MAX_NAME_LENGTH = 32
SHOWN_DECIMALS = 8
UNIT = units("1")
# The wallet shows no smaller part of an amount.
SHOWN_STEP = UNIT // 10**SHOWN_DECIMALS

# What the steps cost at most, measured for all wallets: staking with its permission, and taking
# out with the move to the wallet.
STAKE_CHI = 4_500
TAKE_OUT_CHI = 10_000

StepKind = Literal["stake", "take_out", "collect", "fetch"]


# What the network has


class Terms(Document):
    days: int
    minimum_own: str
    minimum_total: str
    # Whether validators vote on who is active. Otherwise the stake decides.
    voted: bool


STATUS = {
    "earning": ("Active", None),
    "waiting": (
        "Not active yet",
        "This validator is not active yet. Until it is, stake there earns nothing.",
    ),
    "low": (
        "Too little stake",
        "This validator has less stake than it needs to be active. While it is not active, "
        "stake there earns nothing.",
    ),
    "jailed": (
        "Shut out",
        "The network has shut this validator out for a fault. Until it is let in again, "
        "stake there earns nothing.",
    ),
    "leaving": (
        "Stops soon",
        "This validator stops soon. From then on, stake there earns nothing. "
        "Take your stake out and choose another validator.",
    ),
    "left": (
        "Stopped",
        "This validator has stopped, so stake there earns nothing. "
        "Take your stake out and choose another validator.",
    ),
}
PENALTY = (
    "A penalty for this validator is being decided. Until then nothing can be staked, "
    "taken out or moved, and stake there can shrink."
)


class Validator(Document):
    account: Address
    # What it calls itself. Anybody can take any name.
    name: str | None
    # The part of the rewards it keeps, in percent.
    fee: str
    total: str
    state: Literal["earning", "waiting", "low", "jailed", "leaving", "left"]
    penalty: bool
    # Whether it takes new stake.
    open: bool

    @computed_field
    @property
    def status(self) -> str:
        return "Penalty open" if self.penalty else STATUS[self.state][0]

    @computed_field
    @property
    def note(self) -> str | None:
        """What the status means for stake there, if not all is well."""
        parts = [STATUS[self.state][1], PENALTY if self.penalty else None]
        return " ".join(filter(None, parts)) or None

    @property
    def title(self) -> str:
        return self.name or short_address(self.account)


class Position(Document):
    validator: Validator
    # What the stake is worth now: penalties are taken off.
    amount: str
    rewards: str
    # Where the rewards go if that is not the account.
    rewards_to: str | None


class Leaving(Document):
    """Stake that was taken out and is not in the wallet yet."""

    id: int
    validator: Validator
    amount: str
    # None for a block or two, until the network has set the date.
    free_at: int | None
    days: int
    # Whether it was the own stake of a validator's account.
    own: bool


class OwnStake(Document):
    validator: Validator
    amount: str
    # The part that can't be taken out before `bonus_until`.
    bonus: str
    bonus_until: int | None


class Overview(Document):
    terms: Terms
    # Those to choose from first, active ones with the lowest fee at the top.
    validators: list[Validator]
    positions: list[Position]
    # The earliest date first.
    leaving: list[Leaving]
    own: OwnStake | None
    # How much the contract may already take from the account.
    approved: str

    def position(self, account: str) -> Position | None:
        return next((item for item in self.positions if item.validator.account == account), None)

    def total(self, field: Literal["amount", "rewards"]) -> str:
        return total(getattr(item, field) for item in self.positions)


def total(amounts: Iterable[str]) -> str:
    return decimal_text(sum(map(units, amounts)))


async def read_validators(client) -> dict[str, Validator]:
    return {row["account"]: parse_validator(row) for row in await validator_records(client)}


async def read_overview(client, account: str) -> Overview:
    """What the node can't answer raises an error: an amount is never guessed."""
    # One after the other, because a node answers only a few such questions at a time.
    terms = parse_terms(await client.call(STAKING, "get_policy_config", {}))
    records = await validator_records(client)
    known = {row["account"]: parse_validator(row) for row in records}
    approved = read_amount(await client.get_state("currency", "approvals", account, STAKING) or 0)
    positions = await read_positions(client, account, known)
    entries = await waiting_entries(client, account)
    leaving = [parse_leaving(entry, known) for entry in entries]
    own = next(
        (parse_own(row, known[account]) for row in records if row["account"] == account), None
    )
    held = {item.validator.account for item in positions}
    return Overview(
        terms=terms,
        validators=[
            item
            for item in by_choice(known.values())
            if item.account != account and (item.state != "left" or item.account in held)
        ],
        positions=positions,
        leaving=sorted(leaving, key=lambda entry: (entry.free_at or 2**53, entry.id)),
        own=own,
        approved=approved,
    )


async def validator_records(client) -> list[dict]:
    return await read_pages(
        client, "get_validators_page", "validators", {"limit": VALIDATORS_PER_PAGE}
    )


async def read_pages(client, function: str, field: str, kwargs: dict) -> list[dict]:
    rows, cursor = [], None
    while True:
        page = await client.call(STAKING, function, {**kwargs, "cursor": cursor})
        rows.extend(page[field])
        if (cursor := page.get("next_cursor")) is None:
            return rows


async def read_positions(client, account: str, known: dict[str, Validator]) -> list[Position]:
    names, shares = list(known), []
    for start in range(0, len(names), READS_AT_A_TIME):
        shares += await asyncio.gather(
            *(
                client.get_state(STAKING, "delegation_shares", account, name)
                for name in names[start : start + READS_AT_A_TIME]
            )
        )
    positions = []
    for name, share in zip(names, shares, strict=True):
        if read_amount(share or 0) == "0":
            continue
        stake = await client.call(
            STAKING, "get_delegation", {"delegator": account, "validator": name}
        )
        target = stake["reward_key"]
        positions.append(
            Position(
                validator=known[name],
                amount=read_amount(stake["amount"]),
                rewards=read_amount(stake["pending_rewards"]),
                rewards_to=None if target == account else target,
            )
        )
    return positions


async def waiting_entries(client, account: str) -> list[dict]:
    """All waiting entries. One that is moved out meanwhile makes the cursor stale: read again."""
    for attempt in range(3):
        try:
            return await read_pages(
                client, "get_pending_unbond_page", "unbonds", {"owner": account}
            )
        except XianException as exc:
            if attempt == 2 or "stale unbond cursor" not in str(exc):
                raise


async def read_funds(client, account: str) -> "Funds":
    return Funds(
        balance=read_amount(await client.get_state("currency", "balances", account) or 0),
        policy=await public_fee_policy(client),
    )


async def free_stake(client, account: str, now: int) -> str:
    """How much taken out stake the account can move to its wallet now."""
    ready: list[str] = []
    for entry in await waiting_entries(client, account):
        amount, free_at = read_amount(entry["amount"]), read_time(entry["unlock_at"])
        if is_due(free_at, amount, now) and not await client.get_state(
            "validator_penalties", "pending_counts", entry["validator"]
        ):
            ready.append(amount)
    return total(ready)


async def rewards_received(client, account: str) -> str | None:
    """The rewards that reached the account so far. None if this node can't tell."""
    events, complete = await matching_events(
        client, STAKING, "DelegatorRewardClaimed", {"delegator": account}
    )
    if not complete:
        return None
    try:
        return total(
            read_amount((event.data or {}).get("amount"))
            for event in events
            if (event.data_indexed or {}).get("recipient") == account
        )
    except WalletError:
        return None


def parse_terms(policy: dict) -> Terms:
    return Terms(
        days=policy["unbonding_period_days"],
        minimum_own=read_amount(policy["min_self_bond"]),
        minimum_total=read_amount(policy["min_total_bond"]),
        voted=policy["selection_mode"] == "manual",
    )


def parse_validator(record: dict) -> Validator:
    registered = record["status"] in ("pending", "active", "approved")
    penalty = record["pending_slash_count"] != 0
    # Penalties took its whole pool, but shares are left: the contract takes nothing new.
    emptied = (
        read_amount(record["total_shares"]) != "0" and read_amount(record["total_delegated"]) == "0"
    )
    return Validator(
        account=record["account"],
        name=clean_name(record["moniker"]),
        fee=f"{record['commission_bps'] / 100:g}",
        total=read_amount(record["total_bond"]),
        state=validator_state(record, registered),
        penalty=penalty,
        open=registered and not record["jailed"] and not penalty and not emptied,
    )


def validator_state(record: dict, registered: bool) -> str:
    if record["jailed"]:
        return "jailed"
    if record["status"] == "leaving":
        return "leaving"
    if not registered:
        return "left"
    if not record["meets_min_bonds"]:
        return "low"
    return "earning" if record["active"] else "waiting"


def parse_leaving(entry: dict, known: dict[str, Validator]) -> Leaving:
    return Leaving(
        id=entry["unbond_id"],
        validator=known[entry["validator"]],
        amount=read_amount(entry["amount"]),
        free_at=read_time(entry["unlock_at"]),
        days=entry["unbonding_period_days"],
        own=entry["kind"] != "delegation",
    )


def parse_own(record: dict, validator: Validator) -> OwnStake | None:
    amount = read_amount(record["self_bond"])
    if amount == "0" and validator.state == "left":
        return None
    return OwnStake(
        validator=validator,
        amount=amount,
        bonus=read_amount(record["locked_bonus"]),
        bonus_until=read_time(record["locked_bonus_until"]),
    )


def read_amount(value: object) -> str:
    if isinstance(value, dict):
        value = decode_wire_numbers(value)
    if isinstance(value, bool) or not isinstance(value, int | ContractingDecimal):
        raise WalletError("unreadable_stake", "The node sent an amount this wallet cannot read.")
    return canonical_fixed(value)


def read_time(value: object) -> int | None:
    """The first full second at or after a time of the chain: nothing is called free too early."""
    if value is None:
        return None
    moment = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    return int(moment.timestamp()) + 1


def clean_name(moniker: object) -> str | None:
    """One line without characters that hide or turn other text, or towers of accents."""
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(moniker or "")))
    kept: list[str] = []
    for char in text:
        kinds = [unicodedata.category(other)[0] for other in (*kept[-2:], char)]
        if kinds[-1] != "C" and kinds != ["M", "M", "M"]:
            kept.append(char)
    name = re.sub(" +", " ", "".join(kept)).strip()
    if len(name) > MAX_NAME_LENGTH:
        name = f"{name[: MAX_NAME_LENGTH - 1]}…"
    return name or None


def by_choice(validators: Iterable[Validator]) -> list[Validator]:
    return sorted(
        validators,
        key=lambda item: (
            not item.open,
            item.open and item.state != "earning",
            float(item.fee),
            -units(item.total),
        ),
    )


def is_due(free_at: int | None, amount: str, now: int) -> bool:
    return free_at is not None and free_at <= now and amount != "0"


def awaits_payout(entry: Leaving, now: int) -> bool:
    return is_due(entry.free_at, entry.amount, now) and not entry.validator.penalty


# What is possible


@dataclass(frozen=True)
class Funds:
    balance: str
    policy: FeePolicy

    def quoted(self, policy: FeePolicy | None) -> "Funds":
        return Funds(self.balance, policy or self.policy)

    def fee(self, chi: int) -> int:
        """Reserve a budget in units. Future withdrawal estimates can span several calls."""
        if chi <= self.policy["max_tx_chi"]:
            return units(format(fee_reservation(chi, self.policy), "f"))
        if self.policy["tx_fee_mode"] == "free_metered":
            return 0
        return -(-chi * UNIT // self.policy["chi_rate"])


@dataclass(frozen=True)
class Room:
    """How much can be staked so that everything can still be taken out again, in units."""

    fee: int
    reserve: int
    max: int


def staking_room(overview: Overview, funds: Funds, account: str, chi: int = STAKE_CHI) -> Room:
    others = [
        item
        for item in overview.positions
        if item.validator.account != account and item.amount != "0"
    ]
    fee, reserve = funds.fee(chi), funds.fee(TAKE_OUT_CHI * (len(others) + 1))
    rest = max(0, units(funds.balance) - fee - reserve)
    return Room(fee, reserve, rest - rest % SHOWN_STEP)


def require_room(overview: Overview, funds: Funds, step: "Step", chi: int = STAKE_CHI) -> None:
    room = staking_room(overview, funds, step.validator, chi)
    if units(step.amount) > room.max:
        raise WalletError(
            "not_enough_xian",
            f"You can stake at most {xian(decimal_text(room.max))}. "
            "The rest has to stay for the fees of staking and of taking it out again.",
        )


def require_fee(funds: Funds, chi: int) -> None:
    fee = funds.fee(chi)
    if units(funds.balance) < fee:
        raise WalletError(
            "not_enough_xian",
            f"Your balance does not cover the network fee of {xian(decimal_text(fee))}.",
        )


@dataclass(frozen=True)
class Step:
    """One thing somebody does with stake. The amount is what goes in or comes out."""

    kind: StepKind
    amount: str
    validator: str | None = None
    entry: int | None = None

    @property
    def call(self) -> tuple[str, str, dict]:
        amount = {"amount": {"__fixed__": self.amount}}
        name, kwargs = {
            "stake": ("delegate", {"validator": self.validator, **amount}),
            "take_out": ("undelegate", {"validator": self.validator, **amount}),
            "collect": ("claim_rewards", {"validator": self.validator}),
            "fetch": ("claim_unbond", {"unbond_id": self.entry}),
        }[self.kind]
        return STAKING, name, kwargs

    @property
    def permission(self) -> tuple[str, str, dict]:
        """The call that has to come before staking."""
        return "currency", "approve", {"amount": {"__fixed__": self.amount}, "to": STAKING}


def stake_step(overview: Overview, funds: Funds, account: str, amount: str) -> Step:
    validator = find_validator(overview, account)
    if not validator.open:
        raise WalletError("validator_closed", validator.note or TAKES_NOTHING)
    step = Step("stake", exact_amount(amount), account)
    # Before the permission, both steps have to be affordable. Afterwards only the exact fee counts.
    if not is_allowed(overview, step):
        require_room(overview, funds, step)
    return step


def find_validator(overview: Overview, account: str) -> Validator:
    if overview.own and overview.own.validator.account == account:
        raise WalletError("own_validator", REFUSALS["Use bond_self."])
    for validator in overview.validators:
        if validator.account == account:
            return validator
    raise WalletError("unknown_validator", "No validator has this address. See staking validators.")


def take_out_step(overview: Overview, account: str, amount: str | None) -> Step:
    """Without an amount, everything. So does an amount that leaves only a rest nobody sees."""
    position = find_position(overview, account)
    held = position.amount
    if amount is None:
        return Step("take_out", held, account)
    amount = exact_amount(amount)
    rest = units(held) - units(amount)
    if rest < 0:
        raise WalletError(
            "not_enough_stake", f"You have {xian(held)} here. Take out this much or less."
        )
    return Step("take_out", held if rest < SHOWN_STEP else amount, account)


def find_position(overview: Overview, account: str) -> Position:
    if position := overview.position(account):
        return position
    raise WalletError("no_stake", "You have no stake here.")


def collect_step(overview: Overview, account: str) -> Step:
    rewards = find_position(overview, account).rewards
    if rewards == "0":
        raise WalletError("no_rewards", "There are no rewards to collect here.")
    return Step("collect", rewards, account)


def fetch_step(overview: Overview, number: int, now: int) -> Step:
    for entry in overview.leaving:
        if entry.id == number:
            if awaits_payout(entry, now):
                return Step("fetch", entry.amount, entry=number)
            raise WalletError("not_free", leaving_text(entry, now))
    raise WalletError(
        "unknown_entry", f"Nothing with the number {number} is on its way out. See staking show."
    )


def is_allowed(overview: Overview, step: Step) -> bool:
    return units(overview.approved) >= units(step.amount)


# What somebody reads


def short_address(address: str) -> str:
    return f"{address[:6]}...{address[-4:]}"


def amount_text(amount: str) -> str:
    """As a person reads it: `1,234.5`. Cut after 8 decimals, and a smaller rest is not called 0."""
    whole, _, rest = amount.partition(".")
    fraction = rest[:SHOWN_DECIMALS].rstrip("0")
    if whole == "0" and rest and not fraction:
        return f"less than 0.{'0' * (SHOWN_DECIMALS - 1)}1"
    return f"{int(whole):,}" + (f".{fraction}" if fraction else "")


def xian(amount: str) -> str:
    return f"{amount_text(amount)} XIAN"


def days_text(days: int) -> str:
    return "1 day" if days == 1 else f"{days} days"


def date_text(moment: int, form: str = "%Y-%m-%d %H:%M UTC") -> str:
    return datetime.fromtimestamp(moment, UTC).strftime(form)


def leaving_text(entry: Leaving, now: int) -> str:
    """When taken out stake is free, or why it is not."""
    if entry.amount == "0":
        return "Penalties took all of it."
    if entry.free_at is None:
        return f"Free in {days_text(entry.days)}, the date comes with the next block."
    if awaits_payout(entry, now):
        return "Free."
    if entry.free_at <= now:
        return "Held back until a penalty is decided."
    return f"Free on {date_text(entry.free_at)}."


def origin(entry: Leaving) -> str:
    return "Your own stake" if entry.own else entry.validator.title


@dataclass(frozen=True)
class Review:
    """What somebody reads before the wallet signs a step."""

    title: str
    facts: list[str]
    warnings: list[str]
    rows: dict[str, str]


def review_step(overview: Overview, step: Step, funds: Funds, chi: int) -> Review:
    if step.kind == "fetch":
        entry = next(item for item in overview.leaving if item.id == step.entry)
        title, facts, warning, rows = (
            "You move to your wallet",
            ["After this you can spend it like the rest of your balance."],
            None,
            {"From": origin(entry)},
        )
    else:
        title, facts, warning, rows = review_validator_step(overview, step, funds, chi)
    cost = COST_WARNINGS[step.kind] if costs_more(step, funds, chi) else None
    return Review(title, facts, list(filter(None, [cost, warning])), rows)


def review_validator_step(overview: Overview, step: Step, funds: Funds, chi: int):
    validator = find_validator(overview, step.validator)
    position = overview.position(step.validator)
    if step.kind == "stake":
        rows = {"With": validator.title, **reward_rows(position, "Rewards paid as well")}
        return "You stake", stake_facts(overview.terms, validator), validator.note, rows
    if step.kind == "take_out":
        facts, warning = take_out_facts(overview, position, step.amount)
        rows = {"From": validator.title, **reward_rows(position, "Rewards paid as well")}
        return "You take out", facts, warning, rows
    fact = (
        "The rewards go to the other address below, not to this account."
        if position.rewards_to
        else "The rewards go to your balance at once. Your stake stays where it is."
    )
    rows = {"From": validator.title, **reward_rows(position, "Rewards")}
    return "You collect", [fact], reserve_warning(overview, position, funds, chi), rows


def reward_rows(position: Position | None, label: str) -> dict[str, str]:
    """Every step with a validator pays the open rewards. They grow until then."""
    if position is None or position.rewards == "0":
        return {}
    target = {"Rewards go to": position.rewards_to} if position.rewards_to else {}
    return {label: f"at least {xian(position.rewards)}", **target}


def stake_facts(terms: Terms, validator: Validator) -> list[str]:
    return [
        f"Taking it out again takes {days_text(terms.days)}. In that time it earns nothing.",
        "If the validator breaks the rules, the network takes a part of its stake, "
        "and the same part of yours.",
        "Rewards come from the fees people pay on the network. That can be very little, and "
        f"nobody can promise an amount. The validator keeps {validator.fee} % of them.",
    ]


def take_out_facts(overview: Overview, position: Position, amount: str):
    """What happens when `amount` is taken out, and what it does to the validator."""
    if position.amount == "0":
        fact = "Penalties have taken all of this stake. This only takes the entry off your list."
        return [fact], None
    terms, validator = overview.terms, position.validator
    when = "at the latest in" if validator.state == "left" else "in"
    facts = [
        f"The money is free {when} {days_text(terms.days)}. Then you move it to your wallet with "
        "a second transaction: staking fetch.",
        "Until then it earns nothing, and a penalty for the validator can still reduce it.",
    ]
    if not endangers(overview, validator, amount):
        return facts, None
    until = " until the other validators let it in again" if terms.voted else ""
    return facts, (
        f"Without this the validator has less than {xian(terms.minimum_total)} in total and stops "
        f"being active{until}. All stake left there, yours and that of others, then earns nothing."
    )


def endangers(overview: Overview, validator: Validator, amount: str) -> bool:
    """Whether a validator stops being active when `amount` is taken out. The last one stays."""
    everybody = [*overview.validators, *([overview.own.validator] if overview.own else [])]
    others = any(
        item.state == "earning" and item.account != validator.account for item in everybody
    )
    left = units(validator.total) - units(amount)
    return validator.state == "earning" and others and left < units(overview.terms.minimum_total)


COST_WARNINGS = {
    "stake": "Taking it out again costs more than this amount.",
    "take_out": "The fees for taking this out and moving it to your wallet are higher than "
    "what you get.",
    "collect": "The fee is higher than the rewards. Wait until more has come together.",
    "fetch": "The fee is higher than what you get.",
}


def costs_more(step: Step, funds: Funds, chi: int) -> bool:
    """Whether a step, with the one that has to follow it, costs more than it moves."""
    if step.kind in ("stake", "take_out"):
        chi = max(chi, TAKE_OUT_CHI)
    return funds.fee(chi) > units(step.amount)


def reserve_warning(overview: Overview, position: Position, funds: Funds, chi: int) -> str | None:
    """Says so if collecting takes the XIAN that has to stay for taking the stake out."""
    room = staking_room(overview, funds, position.validator.account, chi)
    arrives = 0 if position.rewards_to else units(position.rewards)
    if units(funds.balance) - room.fee + arrives >= room.reserve:
        return None
    reserve = xian(decimal_text(room.reserve))
    return (
        f"After this, less than {reserve} are left in your wallet. "
        "You need that much to take your stake out again."
    )


NOT_YET = "The network has not reached the date yet. Try again in a minute."
TAKES_NOTHING = "This validator takes no new stake now. Choose another one."
REFUSALS = {
    "Validator penalty pending.": "A penalty for this validator is being decided. Until then "
    "nothing can be staked, taken out or moved. Try again later.",
    "Closed.": TAKES_NOTHING,
    "Delegation pool fully slashed.": TAKES_NOTHING,
    "Not enough delegated stake.": "Your stake is worth less than this now. "
    "Look at the amount again.",
    "Undelegation too small.": "This amount is too small. Take out a larger amount.",
    "Unbond time anchor pending.": NOT_YET,
    "Unbond is still locked.": NOT_YET,
    "Unbond already claimed.": "This is already in your wallet.",
    "Use bond_self.": "This is your own validator. Its stake is managed with the validator's "
    "tools, not here.",
}


def refusal(message: str) -> str | None:
    """What to do about a refusal of the contract. None if the message is none of them."""
    if message.startswith("Not enough coins approved to send."):
        return "The permission for this amount is missing. Start again with the first step."
    if message.startswith("Not enough coins to send."):
        return "Your balance does not cover this. Choose a smaller amount."
    return REFUSALS.get(message)
