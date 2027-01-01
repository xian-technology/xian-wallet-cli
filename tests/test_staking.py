"""Staking: what the wallet reads, allows and says. The values are those of the xian-js tests."""

import asyncio
import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from conftest import OldNetwork, paid_policy
from textual.widgets import OptionList, Static
from typer.testing import CliRunner
from xian_py.exception import XianException
from xian_py.wallet import Wallet
from xian_runtime_types.decimal import ContractingDecimal

from xian_wallet_cli import chain, cli, staking, staking_cli
from xian_wallet_cli.activity import PENDING_SECONDS, Activity
from xian_wallet_cli.chain import Finality, now
from xian_wallet_cli.dashboard import WalletApp
from xian_wallet_cli.domain import CallPlan, Network, WalletError
from xian_wallet_cli.presentation import reviewed_action
from xian_wallet_cli.staking import Funds, Leaving, Overview, Position, Step, Terms, Validator
from xian_wallet_cli.state import Store
from xian_wallet_cli.vault import Account, AccountBackup

OWNER = Wallet("11" * 32)
ME, FRIEND = OWNER.public_key, "f" * 64
NETWORK = Network(chain_id="wallet-test", first_block_hash="A" * 64)
fixed = ContractingDecimal


def address(number):
    return f"{number:064x}"


BERLIN, OTHER, STOPPED = address(1), address(2), address(3)


def record(account, **change):
    return {
        "account": account,
        "status": "active",
        "active": True,
        "meets_min_bonds": True,
        "jailed": False,
        "moniker": "",
        "commission_bps": 725,
        "pending_slash_count": 0,
        "self_bond": 500_000,
        "locked_bonus": 0,
        "locked_bonus_until": None,
        "total_bond": 600_000,
        "total_shares": 0,
        "total_delegated": 0,
        **change,
    }


def unbond(number, **change):
    return {
        "unbond_id": number,
        "validator": BERLIN,
        "amount": fixed("5.5"),
        "kind": "delegation",
        "unlock_at": "2026-12-15 10:00:00.250000",
        "unbonding_period_days": 14,
        **change,
    }


class Chain(OldNetwork):
    """A node with the staking contract. It answers one simulation at a time, like a real one."""

    def __init__(self, validators=(), stakes=None, unbonds=(), **change):
        self.validators, self.stakes, self.unbonds = list(validators), stakes or {}, list(unbonds)
        self.mode, self.balance, self.approved = "manual", 1000, None
        self.rewards, self.index, self.stale, self.known = [], True, False, True
        self.refusal, self.receipts, self.estimates = None, {}, {}
        vars(self).update(change)
        self.client, self.busy = self, False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def identity(self):
        return NETWORK

    async def has_function(self, contract, function):
        assert (contract, function) == ("validators", "get_validators_page")
        return self.known

    async def nonce(self, _sender):
        return 3

    async def estimate(self, payload):
        if self.refusal:
            raise WalletError("simulation_failed", self.refusal)
        return self.estimates.get(payload["function"], 3_000)

    async def lookup(self, tx_hash):
        return self.receipts.get(tx_hash)

    async def call(self, contract, function, kwargs):
        if (contract, function) == ("con_nameservice", "primary_name"):
            return None
        assert contract == "validators" and not self.busy
        self.busy = True
        await asyncio.sleep(0)
        self.busy = False
        return getattr(self, function)(**kwargs)

    def get_policy_config(self):
        return {
            "unbonding_period_days": 14,
            "min_self_bond": 100_000,
            "min_total_bond": 500_000,
            "selection_mode": self.mode,
        }

    def page(self, field, items, cursor, limit):
        end = (cursor or 0) + limit
        return {
            field: items[cursor or 0 : end],
            "next_cursor": end if end < len(items) else None,
        }

    def get_validators_page(self, cursor, limit):
        assert limit == 25
        return self.page("validators", self.validators, cursor, limit)

    def get_delegation(self, delegator, validator):
        assert delegator == ME
        amount, rewards, *target = self.stakes[validator]
        return {
            "amount": amount,
            "pending_rewards": rewards,
            "reward_key": target[0] if target else ME,
        }

    def get_pending_unbond_page(self, owner, cursor):
        assert owner == ME
        if self.stale and cursor:
            self.stale = False
            self.unbonds.pop(0)
            raise XianException("Invalid or stale unbond cursor.")
        return self.page("unbonds", self.unbonds, cursor, 100)

    async def get_fee_policy(self):
        return paid_policy(500)

    async def get_state(self, contract, variable, *keys):
        match contract, variable, *keys:
            case "currency", "approvals", owner, "validators" if owner == ME:
                return self.approved
            case "currency", "balances", owner if owner == ME:
                return self.balance
            case "validators", "delegation_shares", owner, validator if owner == ME:
                return 1 if validator in self.stakes else None
            case "validator_penalties", "pending_counts", validator:
                rows = [row for row in self.validators if row["account"] == validator]
                return rows[0]["pending_slash_count"] if rows else None
        raise AssertionError((contract, variable, keys))

    async def event_page(self, contract, event, *, filters, limit, after_id):
        assert (contract, event) == ("validators", "DelegatorRewardClaimed")
        assert (filters, limit) == ({"delegator": ME}, 1_000)
        if not self.index:
            raise XianException("Unknown query path: event_page")
        rows = self.rewards[after_id : after_id + 2]
        return SimpleNamespace(
            items=[
                SimpleNamespace(data_indexed={"recipient": target}, data={"amount": amount})
                for target, amount in rows
            ],
            scanned_id=after_id + len(rows),
            full=len(rows) == 2,
        )


def read(**chain):
    return asyncio.run(staking.read_overview(Chain(**chain), ME))


# Reading


def test_reads_every_stake_at_what_it_is_worth_now():
    overview = read(
        validators=[record(BERLIN, moniker="Berlin"), record(OTHER), record(STOPPED)],
        stakes={BERLIN: (fixed("95.000000000000000000000000000001"), fixed("0.25")),
                STOPPED: (5, 1, FRIEND)},
        approved=fixed("12.5"),
    )  # fmt: skip
    berlin, stopped = overview.positions
    assert (berlin.amount, berlin.rewards) == ("95.000000000000000000000000000001", "0.25")
    assert (berlin.rewards_to, stopped.rewards_to) == (None, FRIEND)
    assert overview.total("amount") == "100.000000000000000000000000000001"
    assert overview.total("rewards") == "1.25"
    assert overview.approved == "12.5"
    assert (berlin.validator.name, berlin.validator.fee) == ("Berlin", "7.25")
    assert (berlin.validator.total, berlin.validator.open) == ("600000", True)
    assert overview.terms == Terms(
        days=14, minimum_own="100000", minimum_total="500000", voted=True
    )
    assert read(mode="hybrid").terms.voted is False


def test_reads_all_pages_and_starts_over_when_the_list_changes():
    overview = read(
        validators=[record(address(n + 1)) for n in range(60)],
        stakes={address(60): (7, 0)},
        unbonds=[unbond(n + 1, amount=1) for n in range(230)],
        stale=True,
    )
    assert len(overview.validators) == 60
    assert [item.validator.account for item in overview.positions] == [address(60)]
    assert [entry.id for entry in overview.leaving] == list(range(2, 231))


def test_asks_again_only_for_a_stale_cursor():
    chain, calls = Chain(), []

    def away(**_kwargs):
        calls.append(1)
        raise XianException("The node is away")

    chain.get_pending_unbond_page = away
    with pytest.raises(XianException, match="away"):
        asyncio.run(staking.read_overview(chain, ME))
    assert len(calls) == 1


@pytest.mark.parametrize("amount", [None, "x", True, 1.5])
def test_shows_no_amount_it_cannot_read(amount):
    with pytest.raises(WalletError, match="cannot read"):
        read(validators=[record(BERLIN)], stakes={BERLIN: (amount, 0)})


@pytest.mark.parametrize(
    "change, state, is_open",
    [
        ({}, "earning", True),
        ({"status": "pending", "active": False}, "waiting", True),
        ({"status": "approved", "meets_min_bonds": False}, "low", True),
        ({"jailed": True, "active": False}, "jailed", False),
        ({"status": "leaving"}, "leaving", False),
        ({"status": "left", "active": False, "meets_min_bonds": False}, "left", False),
        ({"status": "removed", "active": False}, "left", False),
        ({"pending_slash_count": 1}, "earning", False),
        ({"total_shares": 100, "total_delegated": 0}, "earning", False),
        ({"total_shares": 100, "total_delegated": 95}, "earning", True),
    ],
)
def test_tells_what_a_validator_is_doing(change, state, is_open):
    validator = staking.parse_validator(record(BERLIN, **change))
    assert (validator.state, validator.open) == (state, is_open)
    assert validator.penalty == ("pending_slash_count" in change)


def test_says_what_a_state_means():
    active = staking.parse_validator(record(BERLIN))
    assert (active.status, active.note) == ("Active", None)
    for state in ("waiting", "low", "jailed", "leaving", "left"):
        assert "earns nothing" in active.model_copy(update={"state": state}).note
    both = active.model_copy(update={"state": "jailed", "penalty": True})
    assert both.status == "Penalty open"
    assert "shut this validator out" in both.note and "A penalty for this validator" in both.note


def test_lists_those_that_earn_and_keep_the_least_first():
    overview = read(
        validators=[
            record(address(1), status="pending", active=False, commission_bps=0),
            record(address(2), commission_bps=900),
            record(address(3), jailed=True, commission_bps=0),
            record(address(4), commission_bps=100),
            record(address(5), commission_bps=100, total_bond=700_000),
            record(address(6), status="left"),
        ]
    )
    assert [int(item.account, 16) for item in overview.validators] == [5, 4, 2, 1, 3]


@pytest.mark.parametrize(
    "moniker, name",
    [
        ("  Anna's\n<b>node</b> \u202e\u200b\u0007 ok ", "Anna's <b>node</b> ok"),
        ("x" * 500, "x" * 31 + "…"),
        ("x" * 32, "x" * 32),
        ("नमस्ते cafe\u0301", "नमस्ते café"),
        ("z" + "\u0301" * 40, "\u017a\u0301\u0301"),
        ("", None),
        (" \u200e ", None),
        (None, None),
    ],
)
def test_cleans_names_which_are_texts_of_strangers(moniker, name):
    assert staking.clean_name(moniker) == name


def test_shows_the_stake_of_an_own_validator_apart():
    own = record(
        ME, self_bond=526_000, locked_bonus=500_000, locked_bonus_until="2027-12-27 10:00:00"
    )
    overview = read(validators=[own, record(OTHER)])
    moment = int(datetime(2027, 12, 27, 10, 0, 1, tzinfo=UTC).timestamp())
    assert (overview.own.amount, overview.own.bonus) == ("526000", "500000")
    assert overview.own.bonus_until == moment
    assert [item.account for item in overview.validators] == [OTHER]
    lines = "\n".join(staking_cli.overview_lines(overview, "0"))
    assert "Locked part  500,000 XIAN until 2027-12-27 10:00 UTC" in lines
    for part in ({"locked_bonus_until": "2027-12-27 10:00:00"}, {"locked_bonus": 5}):
        plain = read(validators=[record(ME, **part)])
        assert "Locked part" not in "\n".join(staking_cli.overview_lines(plain, "0"))
    assert read(validators=[record(ME, status="left", self_bond=0)]).own is None
    assert read(validators=[record(OTHER)]).own is None


NOON = int(datetime(2026, 12, 16, tzinfo=UTC).timestamp())


def test_stake_on_its_way_out_has_its_date_and_can_be_fetched_from_then_on():
    entries = [
        unbond(1, unlock_at=None),
        unbond(2, unlock_at="2026-12-20 10:00:00"),
        unbond(3),
        unbond(4, kind="self"),
        unbond(5, amount=0),
        unbond(6, validator=OTHER),
        unbond(7, unlock_at="2026-12-16 00:00:00.5"),
    ]
    chain = {
        "validators": [record(BERLIN), record(OTHER, pending_slash_count=1)],
        "unbonds": entries,
    }
    overview = read(**chain)
    assert [entry.id for entry in overview.leaving] == [3, 4, 5, 6, 7, 2, 1]
    assert overview.leaving[0].free_at == NOON - 14 * 3600 + 1
    assert [e.id for e in overview.leaving if staking.awaits_payout(e, NOON)] == [3, 4]
    assert staking.awaits_payout(overview.leaving[4], NOON + 1)
    assert asyncio.run(staking.free_stake(Chain(**chain), ME, NOON)) == "11"
    texts = {entry.id: staking.leaving_text(entry, NOON) for entry in overview.leaving}
    assert texts[1] == "Free in 14 days, the date comes with the next block."
    assert texts[2] == "Free on 2026-12-20 10:00 UTC."
    assert texts[3] == "Free."
    assert texts[5] == "Penalties took all of it."
    assert texts[6] == "Held back until a penalty is decided."
    assert [staking.origin(overview.leaving[n]) for n in (0, 1)] == [
        "000000...0001",
        "Your own stake",
    ]


def test_counts_the_rewards_that_reached_the_account_itself():
    def received(**chain):
        return asyncio.run(staking.rewards_received(Chain(**chain), ME))

    rewards = [(ME, fixed("0.1")), (FRIEND, 9), (ME, {"__fixed__": "2"}), (ME, 1)]
    assert received(rewards=rewards) == "3.1"
    assert received() == "0"
    # Unknown is not zero.
    assert received(index=False) is None
    assert received(rewards=[(ME, None)]) is None
    assert received(rewards=[(ME, 1)] * 50) is None


def test_a_new_account_has_and_allows_nothing():
    chain = Chain([record(BERLIN)], balance=None)
    assert asyncio.run(staking.read_overview(chain, ME)).approved == "0"
    assert asyncio.run(staking.read_funds(chain, ME)) == Funds("0", paid_policy(500))


@pytest.mark.parametrize("change", [{"self_bond": 0}, {"status": "left"}])
def test_an_own_validator_is_shown_while_it_runs_or_holds_stake(change):
    assert read(validators=[record(ME, **change)]).own is not None


# What is possible


def validator(account=BERLIN, **change):
    fields = {
        "name": None,
        "fee": "7.25",
        "total": "600000",
        "state": "earning",
        "penalty": False,
        "open": True,
    }
    return Validator(account=account, **{**fields, **change})


def position(account=BERLIN, amount="100.123456789", rewards="1.5", rewards_to=None, **change):
    named = {"name": "Berlin"} if account == BERLIN else {}
    return Position(
        validator=validator(account, **{**named, **change}),
        amount=amount,
        rewards=rewards,
        rewards_to=rewards_to,
    )


def leaving(**change):
    fields = {"id": 7, "validator": validator(name="Berlin"), "amount": "5.5", "free_at": 1}
    return Leaving(**{**fields, "days": 14, "own": False, **change})


def overview(*positions, **change):
    positions = list(positions or [position()])
    held = [item.validator for item in positions]
    fields = {
        "terms": Terms(days=14, minimum_own="100000", minimum_total="500000", voted=True),
        "validators": [
            *held,
            *([] if OTHER in {item.account for item in held} else [validator(OTHER)]),
            validator(STOPPED, state="left", open=False),
        ],
        "positions": positions,
        "leaving": [leaving()],
        "own": None,
        "approved": "50",
    }  # fmt: skip
    return Overview(**{**fields, **change})


FUNDS = Funds("1000", paid_policy(500))


def shown_room(state, account, chi=staking.STAKE_CHI, funds=FUNDS):
    room = staking.staking_room(state, funds, account, chi)
    return tuple(map(staking.decimal_text, (room.fee, room.reserve, room.max)))


def test_the_fees_of_taking_everything_out_stay_in_the_wallet():
    assert shown_room(overview(), BERLIN) == ("9", "20", "971")
    assert shown_room(overview(), OTHER) == ("9", "40", "951")
    # Penalties took this one, so nobody has to pay for its way out.
    assert shown_room(overview(position(amount="0")), OTHER) == ("9", "20", "971")
    assert shown_room(overview(), BERLIN, 3_292)[0] == "6.584"
    many = Funds("1000.123456789123", paid_policy(500))
    assert shown_room(overview(), BERLIN, funds=many)[2] == "971.12345678"
    assert shown_room(overview(), BERLIN, funds=Funds("29", paid_policy(500)))[2] == "0"
    assert Funds("1", paid_policy(3)).fee(1) == staking.UNIT // 3 + 1


def test_an_amount_becomes_a_step_or_a_reason():
    state = overview()
    stake = staking.stake_step(state, FUNDS, BERLIN, "971")
    assert stake.call == (
        "validators",
        "delegate",
        {"validator": BERLIN, "amount": {"__fixed__": "971"}},
    )
    assert stake.permission == (
        "currency",
        "approve",
        {"amount": {"__fixed__": "971"}, "to": "validators"},
    )
    with pytest.raises(WalletError, match="at most 971 XIAN"):
        staking.stake_step(state, FUNDS, BERLIN, "971.00000001")
    # The permission is there, so its fee has been paid: the exact fee is checked later.
    allowed = overview(approved="971.5")
    assert staking.stake_step(allowed, FUNDS, BERLIN, "971.5").amount == "971.5"
    for account, sentence in (
        (STOPPED, "has stopped"),
        (FRIEND, "No validator has this address"),
    ):
        with pytest.raises(WalletError, match=sentence):
            staking.stake_step(state, FUNDS, account, "1")
    full = overview(position(open=False))
    with pytest.raises(WalletError, match="takes no new stake"):
        staking.stake_step(full, FUNDS, BERLIN, "1")
    mine = overview(
        own=staking.OwnStake(validator=validator(ME), amount="1", bonus="0", bonus_until=None)
    )
    with pytest.raises(WalletError, match="your own validator"):
        staking.stake_step(mine, FUNDS, ME, "1")


def test_taking_out_leaves_no_rest_that_nobody_sees():
    state = overview()
    for typed in (None, "100.12345678", "100.123456789"):
        assert staking.take_out_step(state, BERLIN, typed).amount == "100.123456789"
    step = staking.take_out_step(state, BERLIN, "100.123")
    assert step.call == (
        "validators",
        "undelegate",
        {"validator": BERLIN, "amount": {"__fixed__": "100.123"}},
    )
    # A rest that everybody shows stays.
    almost = staking.take_out_step(state, BERLIN, "100.123456779")
    assert almost.amount == "100.123456779"
    with pytest.raises(WalletError, match="You have 100.12345678 XIAN here"):
        staking.take_out_step(state, BERLIN, "101")
    with pytest.raises(WalletError, match="no stake here"):
        staking.take_out_step(state, OTHER, None)


def test_collecting_and_fetching_need_something_to_get():
    state = overview(leaving=[leaving(), leaving(id=8, free_at=NOON + 60)])
    collect = staking.collect_step(state, BERLIN)
    assert collect.call == ("validators", "claim_rewards", {"validator": BERLIN})
    assert collect.amount == "1.5"
    with pytest.raises(WalletError, match="no rewards"):
        staking.collect_step(overview(position(rewards="0")), BERLIN)
    fetch = staking.fetch_step(state, 7, NOON)
    assert fetch.call == ("validators", "claim_unbond", {"unbond_id": 7})
    assert fetch.amount == "5.5"
    with pytest.raises(WalletError, match="Free on 2026-12-16 00:01 UTC"):
        staking.fetch_step(state, 8, NOON)
    with pytest.raises(WalletError, match="Nothing with the number 9"):
        staking.fetch_step(state, 9, NOON)


def test_a_balance_that_is_exactly_the_fee_is_enough():
    staking.require_fee(Funds("6", paid_policy(500)), 3_000)
    with pytest.raises(WalletError, match="network fee of 6 XIAN"):
        staking.require_fee(Funds("5.99999999", paid_policy(500)), 3_000)


# The words


@pytest.mark.parametrize(
    "amount, text",
    [
        ("0", "0"),
        ("1234567.5", "1,234,567.5"),
        ("0.123456789", "0.12345678"),
        ("999", "999"),
        ("1000.000000001", "1,000"),
        ("0.00000001", "0.00000001"),
        ("0.000000009", "less than 0.00000001"),
    ],
)
def test_amounts_are_cut_and_a_rest_is_never_called_0(amount, text):
    assert staking.amount_text(amount) == text


def test_the_moment_the_date_comes():
    held = leaving(validator=validator(penalty=True), free_at=NOON)
    assert staking.leaving_text(held, NOON) == "Held back until a penalty is decided."
    assert staking.leaving_text(leaving(free_at=NOON), NOON) == "Free."
    assert staking.leaving_text(leaving(free_at=None, days=1), NOON).startswith("Free in 1 day,")


def review(step, state=None, chi=3_000, balance="1000"):
    return staking.review_step(state or overview(), step, Funds(balance, paid_policy(500)), chi)


def test_the_review_of_staking_names_days_penalties_and_the_part_of_the_validator():
    found = review(Step("stake", "50", BERLIN))
    assert found.title == "You stake" and found.warnings == []
    assert found.rows == {"With": "Berlin", "Rewards paid as well": "at least 1.5 XIAN"}
    text = " ".join(found.facts)
    assert "takes 14 days" in text and "the same part of yours" in text
    assert "nobody can promise" in text and "keeps 7.25 %" in text
    assert review(Step("stake", "20", OTHER)).rows == {"With": "000000...0002"}
    assert review(Step("stake", "20", OTHER)).warnings == []
    assert "Taking it out again" in review(Step("stake", "19", OTHER)).warnings[0]
    low = overview(position(state="low"))
    assert "less stake than it needs" in review(Step("stake", "50", BERLIN), low).warnings[0]


def test_the_review_of_taking_out_warns_about_the_harm_to_the_validator():
    small = position(total="500050", rewards_to=FRIEND)
    found = review(Step("take_out", "60", BERLIN), overview(small))
    assert "less than 500,000 XIAN" in found.warnings[0]
    assert "let it in again" in found.warnings[0]
    assert found.rows == {
        "From": "Berlin",
        "Rewards paid as well": "at least 1.5 XIAN",
        "Rewards go to": FRIEND,
    }
    assert "free in 14 days" in found.facts[0] and "staking fetch" in found.facts[0]
    assert review(Step("take_out", "50", BERLIN), overview(small)).warnings == []
    by_stake = Terms(days=14, minimum_own="100000", minimum_total="500000", voted=False)
    step = Step("take_out", "60", BERLIN)
    assert "let it in again" not in review(step, overview(small, terms=by_stake)).warnings[0]
    # The last active validator stays active.
    last = overview(small, validators=[small.validator, validator(OTHER, state="low")])
    assert review(step, last).warnings == []
    mine = staking.OwnStake(validator=validator(ME), amount="1", bonus="0", bonus_until=None)
    assert review(step, last.model_copy(update={"own": mine})).warnings
    assert review(step, overview(position(total="500050", state="low"))).warnings == []
    gone = review(Step("take_out", "0", BERLIN), overview(position(amount="0")))
    assert "all of this stake" in gone.facts[0]
    left = review(Step("take_out", "50", BERLIN), overview(position(state="left")))
    assert "at the latest in 14 days" in left.facts[0]
    assert "higher than what you get" in review(Step("take_out", "19.9", BERLIN)).warnings[0]


def test_the_review_of_collecting_warns_when_it_eats_the_way_out():
    step = Step("collect", "1.5", BERLIN)
    fee = "The fee is higher than the rewards. Wait until more has come together."
    short = (
        "After this, less than 20 XIAN are left in your wallet. "
        "You need that much to take your stake out again."
    )

    def warnings(balance, rewards, **change):
        state = overview(position(rewards=rewards, **change))
        return review(Step("collect", rewards, BERLIN), state, balance=balance).warnings

    assert review(step).title == "You collect" and "to your balance" in review(step).facts[0]
    assert warnings("25.9", "0.01") == [fee, short]
    assert warnings("26", "0.01") == [fee]
    # The rewards arrive in the wallet, unless they go to another address.
    assert warnings("19", "7") == []
    assert warnings("19", "7", rewards_to=FRIEND) == [short]
    elsewhere = overview(position(rewards_to=FRIEND))
    assert "other address" in review(step, elsewhere).facts[0]
    both = overview(position(rewards="7"), position(OTHER, "5", "0"))
    assert (
        "less than 40 XIAN" in review(Step("collect", "7", BERLIN), both, balance="30").warnings[0]
    )


def test_the_review_of_moving_to_the_wallet():
    step = Step("fetch", "5.5", entry=7)
    found = review(step, chi=2_750)
    assert (found.title, found.rows, found.warnings) == (
        "You move to your wallet",
        {"From": "Berlin"},
        [],
    )
    assert "higher than what you get" in review(step, chi=2_751).warnings[0]


@pytest.mark.parametrize(
    "message, sentence",
    [
        ("Closed.", "takes no new stake"),
        ("Unbond already claimed.", "already in your wallet"),
        ("Not enough coins approved to send. You have 0 and are trying", "Start again"),
        ("Not enough coins to send. You have 0", "does not cover this"),
    ],
)
def test_a_refusal_says_what_to_do(message, sentence):
    assert sentence in staking.refusal(message)


def test_an_unknown_refusal_stays_as_it_is():
    assert staking.refusal("Something else") is None


# The commands


@pytest.fixture
def wallet(tmp_path, monkeypatch):
    chain = Chain([record(BERLIN, moniker="Berlin"), record(OTHER)])
    monkeypatch.setattr(cli, "Rpc", lambda url: chain)
    store = Store(tmp_path / "wallet")
    store.add("account", "me", AccountBackup(account=Account(name="me", address=ME, kind="watch")))

    def run(*args, code=0, as_json=True):
        options = ["--home", str(store.home), *(["--json"] if as_json else []), "staking"]
        result = CliRunner().invoke(cli.app, [*options, *map(str, args)])
        assert result.exit_code == code, result.output
        if not as_json:
            return result.output
        answer = json.loads(result.stdout)
        return answer["error" if code else "data"]

    def step(*args, **options):
        files = len(list(tmp_path.glob("*.plan")))
        out = tmp_path / f"{files}.plan"
        answer = run(*args, "--from", "me", "--out", out, **options)
        return answer, out

    return SimpleNamespace(chain=chain, store=store, run=run, step=step)


def test_staking_takes_a_permission_and_then_the_stake(wallet):
    wallet.chain.estimates = {"approve": 265, "delegate": 3_290}
    first, out = wallet.step("stake", BERLIN, "12.50")
    assert (first["operation"], first["amount"]) == ("allow", "12.5")
    assert first["step"].startswith("Step 1 of 2") and "same command" in first["next"]
    assert first["chi_limit"] == 267 and first["fee_at_most"] == "0.534"
    plan = json.loads(out.read_text())
    assert (plan["contract"], plan["function"]) == ("currency", "approve")
    assert plan["kwargs"] == {"to": "validators", "amount": {"__fixed__": "12.5"}}
    assert plan["expires_at"] - plan["created_at"] == 300

    # An earlier permission counts, even if its answer was lost.
    wallet.chain.approved = fixed("12.5")
    second, out = wallet.step("stake", BERLIN, "12.5")
    assert second["operation"] == "stake" and second["step"].startswith("Step 2 of 2")
    assert second["next"] == "Approve and submit this proposal."
    plan = json.loads(out.read_text())
    assert (plan["contract"], plan["function"]) == ("validators", "delegate")
    assert plan["kwargs"] == {"validator": BERLIN, "amount": {"__fixed__": "12.5"}}
    wallet.chain.approved = fixed("12.4")
    assert wallet.step("stake", BERLIN, "12.5")[0]["operation"] == "allow"


def test_the_exact_fee_decides_about_the_second_step(wallet):
    wallet.chain.approved, wallet.chain.estimates = 973, {"delegate": 3_498}
    assert wallet.step("stake", BERLIN, "973")[0]["fee_at_most"] == "7"
    wallet.chain.estimates = {"delegate": 3_499}
    error, out = wallet.step("stake", BERLIN, "973", code=2)
    assert "at most 972.998 XIAN" in error["message"] and not out.exists()


def test_the_other_steps_and_their_files(wallet):
    wallet.chain.stakes = {BERLIN: (fixed("100.5"), 7)}
    wallet.chain.unbonds = [unbond(4)]
    for args, function, kwargs in (
        (("take-out", BERLIN), "undelegate", {"validator": BERLIN, "amount": "100.5"}),
        (("take-out", BERLIN, "30"), "undelegate", {"validator": BERLIN, "amount": "30"}),
        (("collect", BERLIN), "claim_rewards", {"validator": BERLIN}),
        (("fetch", "4"), "claim_unbond", {"unbond_id": 4}),
    ):
        answer, out = wallet.step(*args)
        plan = json.loads(out.read_text())
        plan["kwargs"].update(
            {k: v["__fixed__"] for k, v in plan["kwargs"].items() if isinstance(v, dict)}
        )
        assert (plan["contract"], plan["function"]) == ("validators", function)
        assert plan["kwargs"] == kwargs
        assert answer["proposal_id"] and answer["step"] is None


def test_a_step_that_cannot_work_leaves_no_file(wallet):
    wallet.chain.stakes = {BERLIN: (50, 7)}
    wallet.chain.refusal = "Validator penalty pending."
    error, out = wallet.step("take-out", BERLIN, code=2)
    assert error["code"] == "staking_refused" and "Try again later" in error["message"]
    wallet.chain.refusal = "Something else"
    error, _ = wallet.step("take-out", BERLIN, code=2)
    assert error == {"code": "simulation_failed", "message": "Something else"}
    wallet.chain.refusal, wallet.chain.balance = None, 6
    error, _ = wallet.step("collect", BERLIN, code=2)
    assert error["message"] == "Your balance does not cover the network fee of 6.004 XIAN."
    wallet.chain.known = False
    error, _ = wallet.step("collect", BERLIN, code=2)
    assert error["code"] == "no_staking" and not out.exists()


def test_nothing_is_written_when_the_network_changes_while_preparing(wallet):
    other = NETWORK.model_copy(update={"chain_id": "other"})
    seen = iter([NETWORK, other])

    async def identity():
        return next(seen, other)

    wallet.chain.identity = identity
    error, out = wallet.step("stake", BERLIN, "10", code=2)
    assert error["code"] == "network_mismatch" and not out.exists()


@pytest.mark.parametrize(
    "answer, found",
    [
        (b'{"methods": [{"name": "vote"}, {"name": "get_validators_page"}]}', True),
        (b'{"methods": [{"name": "vote"}]}', False),
        (b"\0", False),
        (b"", False),
    ],
)
def test_asks_the_node_whether_it_has_staking(monkeypatch, answer, found):
    async def query(url, path, *, session):
        assert (url, path) == ("http://127.0.0.1:1", "/contract_methods/validators")
        return {"result": {"response": {"value": base64.b64encode(answer).decode() or None}}}

    monkeypatch.setattr(chain, "abci_query_async", query)
    node = chain.Rpc("http://127.0.0.1:1")
    assert asyncio.run(node.has_function("validators", "get_validators_page")) is found


def add_activity(store, status, contract="validators", age=0, sender=ME, tx_hash="B" * 64):
    row = Activity(
        network=NETWORK,
        tx_hash=tx_hash,
        proposal_id="C" * 64,
        sender=sender,
        contract=contract,
        function="delegate",
        timestamp=now() - age,
        status=status,
    )
    store.add("activity", f"wallet-test/{'A' * 64}/{tx_hash}", row)


def landed(status="completed", tx_hash="B" * 64):
    return Finality(tx_hash=tx_hash, status=status, height=5)


def test_a_repeated_command_never_stakes_twice_after_a_lost_answer(wallet):
    add_activity(wallet.store, "pending")
    command = ("stake", BERLIN, "10")
    error, out = wallet.step(*command, code=2)
    assert error["code"] == "earlier_transaction_open" and "B" * 64 in error["message"]
    assert "after 10 minutes" in error["message"]
    # It went through after all. That stays in the way until somebody has looked at it.
    wallet.chain.receipts["B" * 64] = landed()
    for _ in range(2):
        error, _ = wallet.step(*command, code=2)
        assert error["code"] == "earlier_transaction_completed"
    assert not out.exists()

    async def wait(tx_hash, _seconds):
        return wallet.chain.receipts[tx_hash]

    wallet.chain.wait = wait
    receipt = ["--home", str(wallet.store.home), "receipt", "B" * 64]
    assert CliRunner().invoke(cli.app, receipt).exit_code == 0
    wallet.step(*command)


@pytest.mark.parametrize(
    "row, receipt",
    [
        ({"status": "pending", "age": PENDING_SECONDS}, None),
        ({"status": "pending"}, landed("failed")),
        # The permission arrived: going on with the stake is right.
        ({"status": "pending", "contract": "currency"}, landed()),
        ({"status": "pending", "sender": FRIEND}, None),
        ({"status": "approved"}, None),
        ({"status": "completed"}, landed()),
    ],
)
def test_goes_on_when_nothing_can_happen_twice(wallet, row, receipt):
    add_activity(wallet.store, **row)
    wallet.chain.receipts["B" * 64] = receipt
    wallet.step("stake", BERLIN, "10")


def test_an_old_transaction_still_counts_when_it_went_through(wallet):
    add_activity(wallet.store, "pending", age=PENDING_SECONDS * 5)
    wallet.chain.receipts["B" * 64] = landed()
    assert wallet.step("stake", BERLIN, "10", code=2)[0]["code"] == "earlier_transaction_completed"


def test_shows_the_stake_of_an_account(wallet):
    wallet.chain.stakes = {BERLIN: (fixed("1234.5"), fixed("0.25"), FRIEND), OTHER: (1, 0)}
    wallet.chain.unbonds = [unbond(4), unbond(5, unlock_at=None, amount=2)]
    wallet.chain.rewards = [(ME, 3)]
    data = wallet.run("show", "me")
    assert {key: data[key] for key in ("address", "staked", "rewards_to_collect")} == {
        "address": ME,
        "staked": "1235.5",
        "rewards_to_collect": "0.25",
    }
    assert (data["rewards_received"], data["on_its_way_out"]) == ("3", "7.5")
    assert data["ready_to_fetch"] == "5.5"
    assert [(e["id"], e["ready"], e["status"]) for e in data["leaving"]] == [
        (4, True, "Free."),
        (5, False, "Free in 14 days, the date comes with the next block."),
    ]
    assert data["positions"][0]["validator"]["status"] == "Active"
    text = wallet.run("show", "me", as_json=False)
    ready, rest = text.split("Your stake")
    assert "Staked  1,235.5 XIAN" in ready and "4  5.5 XIAN from Berlin. Free." in ready
    assert f"Berlin  1,234.5 XIAN · Rewards 0.25\n  {BERLIN}\n  Rewards go to {FRIEND}" in rest
    assert "5  2 XIAN" in rest and "Your own validator" not in text
    wallet.chain.index = False
    assert wallet.run("show", "me")["rewards_received"] is None
    text = wallet.run("show", "me", as_json=False)
    assert "received so far  unknown" in text and "keeps no history" in text


def test_lists_the_validators_to_choose_from(wallet):
    wallet.chain.validators += [record(STOPPED, status="left"), record(address(4), jailed=True)]
    found = wallet.run("validators")["validators"]
    assert [row["account"] for row in found] == [BERLIN, OTHER, address(4)]
    assert found[0]["fee"] == "7.25" and found[2]["status"] == "Shut out"
    text = wallet.run("validators", as_json=False)
    assert f"Berlin\n  {BERLIN}\n  Active · keeps 7.25 % · 600,000 XIAN staked\n" in text
    assert "takes no new stake now\n  The network has shut this validator out" in text


def test_a_person_reads_the_step_before_approving_it(wallet):
    wallet.chain.approved = 15
    text, _ = wallet.step("stake", BERLIN, "15", as_json=False)
    for part in (
        "You stake  15 XIAN",
        "With  Berlin",
        "- Taking it out again takes 14 days",
        "Warning: Taking it out again costs more",
        "Step 2 of 2",
        "Network fee  at most 6",
    ):
        assert part in text


FIVE = {"amount": {"__fixed__": "5"}, "validator": BERLIN}
PLAIN = "Review contract call"


SENT = {"amount": {"__fixed__": "5"}, "to": FRIEND}
SWAP = {"amountIn": 5, "amountOutMin": 4, "src": "con_a", "to": FRIEND, "pair": 1}


@pytest.mark.parametrize(
    "contract, function, kwargs, title, summary",
    [
        ("validators", "delegate", FIVE, "Review stake", "5 XIAN"),
        ("validators", "undelegate", FIVE, "Review taking out", "5 XIAN"),
        (
            "validators",
            "claim_rewards",
            {"validator": BERLIN},
            "Review collecting rewards",
            "Rewards",
        ),
        (
            "validators",
            "claim_unbond",
            {"unbond_id": 4},
            "Review move to wallet",
            "Taken out stake, number 4",
        ),
        # Whoever adds another address for the rewards gets the plain call with all arguments.
        ("validators", "delegate", {**FIVE, "reward_key": FRIEND}, PLAIN, "validators.delegate"),
        ("validators", "vote", {"proposal_id": 1}, PLAIN, "validators.vote"),
        ("con_dex", "swapExactTokenForToken", SWAP, "Review swap", "5 con_a"),
        ("con_dex", "other", SWAP, PLAIN, "con_dex.other"),
        ("con_a", "swapExactTokenForToken", SWAP, PLAIN, "con_a.swapExactTokenForToken"),
        ("currency", "approve", SENT, "Review allowance", "5 currency"),
        ("con_a", "transfer", SENT, "Review token transfer", "5 con_a"),
        ("con_a", "transfer", {"token_id": 7, "to": FRIEND}, "Review NFT transfer", "con_a / 7"),
        ("con_a", "approve", {**SENT, "more": 1}, PLAIN, "con_a.approve"),
        ("con_a", "transfer", {**SENT, "more": 1}, PLAIN, "con_a.transfer"),
        ("con_a", "other", SENT, PLAIN, "con_a.other"),
        ("con_a", "other", {"token_id": 7, "to": FRIEND}, PLAIN, "con_a.other"),
    ],
)
def test_the_approval_names_the_step(contract, function, kwargs, title, summary):
    plan = CallPlan(
        network=NETWORK,
        sender=ME,
        nonce=0,
        chi_estimate=1,
        chi_limit=1,
        created_at=1,
        expires_at=2,
        contract=contract,
        function=function,
        kwargs=kwargs,
    )
    found = reviewed_action(plan)
    assert found[:2] == (title, summary)
    if "validator" in kwargs and title != PLAIN:
        assert found[2][0][1] == BERLIN


# The full-screen wallet


def drive(wallet, steps):
    async def run():
        app = WalletApp(wallet.store, lambda: wallet.chain)
        async with app.run_test(size=(100, 50)) as pilot:
            await steps(app, pilot)
        return app

    return asyncio.run(run())


async def choose(app, pilot, selector, index=0):
    options = app.query_one(selector, OptionList)
    options.focus()
    options.highlighted = index
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_the_staking_tab_shows_the_stake_and_hands_the_step_to_the_terminal(wallet):
    wallet.chain.stakes = {BERLIN: (100, 7)}
    wallet.chain.unbonds = [unbond(4)]
    seen = []

    async def steps(app, pilot):
        app.query_one("TabbedContent").active = "staking-tab"
        await pilot.pause()
        await choose(app, pilot, "#staking-accounts")
        text = app.query_one("#staking-detail", Static).render().plain
        assert "Staked  100 XIAN" in text and "Ready to move to your wallet" in text
        options = app.query_one("#staking-actions", OptionList)
        seen.extend(str(options.get_option_at_index(n).prompt) for n in range(options.option_count))
        await choose(app, pilot, "#staking-actions", 1)

    app = drive(wallet, steps)
    assert seen == [
        "Move 5.5 XIAN to your wallet",
        "Collect rewards from Berlin · 7 XIAN",
        "Take out of Berlin · 100 XIAN",
        "Stake more with Berlin · Active · keeps 7.25 % · 000000...0001",
        "Stake with 000000...0002 · Active · keeps 7.25 % · 000000...0002",
    ]
    assert app.return_value == staking_cli.Choice("me", "collect", BERLIN)


def test_the_staking_tab_says_when_the_stake_is_unknown(wallet):
    wallet.chain.known = False

    async def steps(app, pilot):
        app.query_one("TabbedContent").active = "staking-tab"
        await pilot.pause()
        await choose(app, pilot, "#staking-accounts")
        text = app.query_one("#staking-detail", Static).render().plain
        assert "could not be loaded" in text and "no staking" in text
        assert app.query_one("#staking-actions", OptionList).option_count == 0

    drive(wallet, steps)


def test_a_node_that_is_away_is_not_a_network_without_staking(wallet):
    async def away():
        raise WalletError("network_error", "The node is away.")

    wallet.chain.identity = away
    wallet.chain.has_function = lambda *_args: away()
    with pytest.raises(WalletError, match="away"):
        asyncio.run(staking_cli.read_free_stake(wallet.chain, ME))


def test_no_step_for_a_validator_with_an_open_penalty_or_nothing_to_collect():
    state = overview(position(rewards="0", penalty=True, open=False), leaving=[])
    assert [choice.kind for _, choice in staking_cli.choices(state, "me")] == ["stake"]


@pytest.mark.parametrize(
    "choice, answers, function, amount",
    [
        (("stake", BERLIN), "30\nPLAN\n", "approve", "30"),
        (("take_out", BERLIN), "\nPLAN\n", "undelegate", "100"),
        (("take_out", BERLIN), "30\nPLAN\n", "undelegate", "30"),
        (("collect", BERLIN), "PLAN\n", "claim_rewards", None),
        (("fetch", "4"), "PLAN\n", "claim_unbond", None),
    ],
)
def test_the_terminal_asks_for_the_rest_of_the_step(
    wallet, tmp_path, monkeypatch, choice, answers, function, amount
):
    wallet.chain.stakes, wallet.chain.unbonds = {BERLIN: (100, 7)}, [unbond(4)]
    monkeypatch.setattr(cli, "require_terminal", lambda _output: None)
    monkeypatch.setattr(WalletApp, "run", lambda _app: staking_cli.Choice("me", *choice))
    out = tmp_path / "step.plan"
    result = CliRunner().invoke(
        cli.app, ["--home", str(wallet.store.home), "ui"], input=answers.replace("PLAN", str(out))
    )
    assert result.exit_code == 0, result.output
    plan = json.loads(out.read_text())
    assert plan["function"] == function
    assert plan["kwargs"].get("amount") == (amount and {"__fixed__": amount})


def test_the_accounts_tab_reminds_of_stake_that_is_free(wallet):
    async def balance(_address):
        return "1"

    wallet.chain.balance = balance
    wallet.chain.unbonds = [unbond(4), unbond(5, unlock_at="2999-01-01 00:00:00")]
    reminder = "5.5 XIAN are free. You took this stake out. Move it to your wallet in Staking."

    async def steps(app, pilot):
        await choose(app, pilot, "#accounts")
        assert reminder in app.query_one("#account-detail", Static).render().plain
        wallet.chain.known = False
        await choose(app, pilot, "#accounts")
        assert "are free" not in app.query_one("#account-detail", Static).render().plain

    drive(wallet, steps)
