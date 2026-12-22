import asyncio
import time

import pytest

from xian_wallet_cli.domain import CallPlan, Network, WalletError
from xian_wallet_cli.telegram import Telegram, callback_decision


def plan():
    now = int(time.time())
    return CallPlan(
        network=Network(chain_id="test", first_block_hash="A" * 64),
        sender="ab" * 32,
        nonce=1,
        chi_estimate=1,
        chi_limit=2,
        created_at=now,
        expires_at=now + 300,
        contract="con_example",
        function="run",
        kwargs={},
    )


def test_messaging_decision_binds_user_chat_and_exact_message():
    challenge = "request-challenge"
    callback = {
        "from": {"id": 42},
        "message": {"chat": {"id": 42, "type": "private"}, "message_id": 7},
        "data": f"approve:{challenge}",
    }
    assert callback_decision(callback, 42, 7, challenge) is True
    assert callback_decision(callback, 42, 7, "other-proposal") is None
    assert callback_decision(callback, 42, 8, challenge) is None
    assert callback_decision(callback, 1, 7, challenge) is None
    callback["data"] = f"decline:{challenge}"
    assert callback_decision(callback, 42, 7, challenge) is False
    callback["message"]["chat"]["type"] = "group"
    assert callback_decision(callback, 42, 7, challenge) is None


def ask_through(monkeypatch, answers):
    """Ask for one decision while Telegram answers each call with the next prepared result."""
    calls = []

    async def call(self, session, method, parameters):
        calls.append((method, parameters.get("offset")))
        result = answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setattr("xian_wallet_cli.telegram.RETRY_SECONDS", 0)
    bot = Telegram("123456:" + "a" * 35, 7)
    return bot, calls


@pytest.mark.parametrize("choice", ["approve", "decline"])
def test_a_decision_survives_telegram_outages(monkeypatch, choice):
    outage = WalletError("telegram_unavailable", "Could not reach the Telegram bot API.")
    challenge = "c" * 32
    monkeypatch.setattr("xian_wallet_cli.telegram.secrets.token_hex", lambda _: challenge)
    query = {
        "id": "9",
        "data": f"{choice}:{challenge}",
        "from": {"id": 7},
        "message": {"message_id": 3, "chat": {"id": 7, "type": "private"}},
    }
    bot, calls = ask_through(
        monkeypatch,
        [
            {"message_id": 3},
            outage,
            [{"update_id": 4, "callback_query": {**query, "data": "approve:old"}}],
            [{"update_id": 5, "callback_query": query}],
            outage,
        ],
    )
    assert asyncio.run(bot.ask(plan())) is (choice == "approve")
    polls = [("getUpdates", 0), ("getUpdates", 0), ("getUpdates", 5)]
    assert calls == [("sendMessage", None), *polls, ("answerCallbackQuery", None)]


def test_an_outage_lasts_at_most_until_the_proposal_expires(monkeypatch):
    outage = WalletError("telegram_unavailable", "Could not reach the Telegram bot API.")
    question = plan()
    bot, calls = ask_through(monkeypatch, [{"message_id": 3}, outage, outage])
    clock = iter([question.created_at, question.expires_at - 1, question.expires_at])
    monkeypatch.setattr("xian_wallet_cli.telegram.now", lambda: next(clock))
    with pytest.raises(WalletError, match="expired"):
        asyncio.run(bot.ask(question))
    assert len(calls) == 2


def test_a_question_telegram_never_received_is_reported(monkeypatch):
    outage = WalletError("telegram_unavailable", "Could not reach the Telegram bot API.")
    bot, calls = ask_through(monkeypatch, [outage])
    with pytest.raises(WalletError, match="Could not reach"):
        asyncio.run(bot.ask(plan()))
    assert calls == [("sendMessage", None)]
