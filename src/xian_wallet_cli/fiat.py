"""What XIAN is worth in dollars, euros and other currencies. An estimate, never for paying.

The browser and mobile wallets do the same with `loadXianDollars` of @xian-tech/client.
"""

import asyncio
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum

from aiohttp import ClientError, ClientSession, ClientTimeout

from .domain import WalletError

RATES_URL = "https://api.frankfurter.dev/v1/latest"
RATE_LASTS = 60 * 60
ANSWER_WITHIN = ClientTimeout(total=8)

# Every one has a rate from the European Central Bank.
Currency = StrEnum(
    "Currency",
    {code: code for code in "USD EUR GBP CHF JPY CNY AUD CAD INR BRL KRW TRY PLN SEK".split()},
)
WITHOUT_CENTS = {Currency.JPY, Currency.KRW}

_rates: dict[Currency, tuple[Decimal, float]] = {}


def _positive(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


async def xian_dollars(node, dollar_token: str) -> Decimal:
    """Dollars for one XIAN, by the reserves of its pool with a token that is worth a dollar."""
    # The DEX files a pool under its two tokens in this order.
    tokens = sorted(("currency", dollar_token))
    pool = await node.state("con_pairs", "toks_to_pair", *tokens)

    async def reserve(token: str) -> Decimal | None:
        if pool is None:
            return None
        side = f"reserve{tokens.index(token)}"
        return _positive(await node.state("con_pairs", "pairs", str(pool), side))

    xian, dollars = await reserve("currency"), await reserve(dollar_token)
    if xian is None or dollars is None:
        raise WalletError("price_unavailable", "There is no price for XIAN on this network yet.")
    return dollars / xian


async def dollar_rate(currency: Currency) -> Decimal:
    """What a dollar costs in the currency. The service learns the currency, no account."""
    if currency is Currency.USD:
        return Decimal(1)
    if (known := _rates.get(currency)) and time.monotonic() - known[1] < RATE_LASTS:
        return known[0]
    try:
        async with (
            ClientSession(timeout=ANSWER_WITHIN) as session,
            session.get(RATES_URL, params={"base": "USD", "symbols": currency.value}) as response,
        ):
            answer = await response.json(content_type=None) if response.ok else {}
        rate = _positive(answer["rates"][currency.value])
    except ClientError, TimeoutError, ValueError, LookupError, TypeError:
        rate = None
    if rate is None:
        raise WalletError("rate_unavailable", f"The {currency} exchange rate could not be loaded.")
    _rates[currency] = rate, time.monotonic()
    return rate


def estimate(amount: str, price: Decimal, currency: Currency) -> str:
    smallest = Decimal(1) if currency in WITHOUT_CENTS else Decimal("0.01")
    value = Decimal(amount) * price
    if 0 < value < smallest:
        return f"< {smallest} {currency}"
    return f"{value.quantize(smallest, ROUND_HALF_UP):,} {currency}"


async def worth(node, dollar_token: str, currency: Currency, amount: str) -> str:
    dollars, rate = await asyncio.gather(xian_dollars(node, dollar_token), dollar_rate(currency))
    return estimate(amount, dollars * rate, currency)
