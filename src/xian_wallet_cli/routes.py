"""The best way from one token to another over the pools of the DEX."""

import asyncio
from dataclasses import dataclass

from .permissions import units
from .staking import READS_AT_A_TIME, read_amount

ROUTER = "con_dex"
PAIRS = "con_pairs"
MAX_POOLS = 3
SIDES = ("token0", "token1")
SWAP_CALLS = {
    "swapExactTokenForToken",
    "swapExactTokensForTokens",
    "swapExactTokenForTokenSupportingFeeOnTransferTokens",
    "swapExactTokensForTokensSupportingFeeOnTransferTokens",
}
# Swaps that land first change the pools, which cost up to 10 chi more on a new one.
# SnakX adds the same.
SWAP_CHI_MARGIN = 10


def is_swap(contract: str, function: str) -> bool:
    return contract == ROUTER and function in SWAP_CALLS


@dataclass(frozen=True)
class Pool:
    number: int
    token0: str
    token1: str

    def other(self, token: str) -> str:
        return self.token1 if token == self.token0 else self.token0


@dataclass(frozen=True)
class Route:
    pools: tuple[Pool, ...]
    tokens: tuple[str, ...]
    # Those that take a fee of their own on every transfer.
    fee_tokens: tuple[str, ...] = ()

    @property
    def path(self) -> list[int]:
        return [pool.number for pool in self.pools]


async def read_all(client, contract: str, keys: list[tuple]) -> dict[tuple, object]:
    found = {}
    for start in range(0, len(keys), READS_AT_A_TIME):
        part = keys[start : start + READS_AT_A_TIME]
        values = await asyncio.gather(*(client.get_state(contract, *key) for key in part))
        found.update(zip(part, values, strict=True))
    return found


async def read_pools(client) -> list[Pool]:
    count = int(read_amount(await client.get_state(PAIRS, "pairs_num") or 0))
    numbers = range(1, count + 1)
    sides = await read_all(
        client, PAIRS, [("pairs", number, side) for number in numbers for side in SIDES]
    )
    return [
        Pool(number, *(str(sides["pairs", number, side]) for side in SIDES)) for number in numbers
    ]


def routes_between(pools: list[Pool], start: str, end: str) -> list[Route]:
    """Every way over at most three pools that visits no token twice, the shortest first."""
    found, open_routes = [], [Route((), (start,))]
    for _ in range(MAX_POOLS):
        longer = []
        for route in open_routes:
            last = route.tokens[-1]
            for pool in pools:
                if last not in (pool.token0, pool.token1) or pool.other(last) in route.tokens:
                    continue
                longer.append(Route((*route.pools, pool), (*route.tokens, pool.other(last))))
        found += [route for route in longer if route.tokens[-1] == end]
        open_routes = longer
    return found


def expected_output(route: Route, reserves: dict, amount: int, fee_bps: int) -> int:
    """What the pools give, in units. The router says it exactly for the route that is chosen."""
    for pool, token in zip(route.pools, route.tokens, strict=False):
        forward = token == pool.token0
        into, out = (
            units(read_amount(reserves["pairs", pool.number, side] or 0))
            for side in (("reserve0", "reserve1") if forward else ("reserve1", "reserve0"))
        )
        paid = amount * (10_000 - fee_bps) // 10_000
        if not into:
            return 0
        amount = paid * out // (into + paid)
    return amount


async def best_route(client, start: str, end: str, amount: str, fee_bps: int) -> Route | None:
    routes = routes_between(await read_pools(client), start, end)
    tokens = sorted({token for route in routes for token in route.tokens})
    flags = await read_all(client, ROUTER, [("fee_on_transfer_tokens", token) for token in tokens])
    fee_tokens = {token for token in tokens if flags["fee_on_transfer_tokens", token] is True}
    # The router refuses a swap that passes through one of them.
    routes = [route for route in routes if not fee_tokens & set(route.tokens[1:-1])]
    numbers = sorted({number for route in routes for number in route.path})
    reserves = await read_all(
        client,
        PAIRS,
        [("pairs", number, side) for number in numbers for side in ("reserve0", "reserve1")],
    )
    outputs = [expected_output(route, reserves, units(amount), fee_bps) for route in routes]
    if not any(outputs):
        return None
    best = routes[outputs.index(max(outputs))]
    own = tuple(token for token in (start, end) if token in fee_tokens)
    return Route(best.pools, best.tokens, own)
