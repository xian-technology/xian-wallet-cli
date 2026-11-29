"""Read every note and serial of a committed native pool through the user's verifying node."""

import asyncio
import re
from time import monotonic

from .domain import NATIVE_POOL, WalletError

SUITE = "xian-matrict-n50-v1"
DIGEST = re.compile("[0-9a-f]{64}")


def check(condition, reason):
    if not condition:
        raise WalletError("invalid_pool_history", reason)


def pool_scope(status, network):
    if status.get("enabled") is not True:
        raise WalletError(
            "pool_disabled", "The selected network does not enable native private XIAN."
        )
    check(status.get("suite") == SUITE, "The node returned an unsupported private XIAN suite.")
    check(status.get("chain_id") == network.chain_id, "The pool belongs to a different chain.")
    pool_id = status.get("pool_id")
    check(
        isinstance(pool_id, str) and DIGEST.fullmatch(pool_id), "Invalid genesis pool identifier."
    )
    return {"chain_id": network.chain_id, "pool": NATIVE_POOL, "pool_id": pool_id}


def check_page(page, initial, previous):
    for field in ("suite", "pool_id", "chain_id", "enabled"):
        check(
            type(page.get(field)) is type(initial[field]) and page[field] == initial[field],
            "Pool identity changed during history scan.",
        )
    for field in ("height", "note_count", "serial_count"):
        check(
            type(page.get(field)) is int and page[field] >= previous[field],
            "Pool height or record counts regressed.",
        )
    if page["height"] == previous["height"]:
        check(
            page.get("app_hash") == previous["app_hash"], "Pool state changed at the same height."
        )


async def prefix(node, initial, kind, count_key, page_size):
    rows = []
    previous = initial
    while len(rows) < initial[count_key]:
        start = len(rows)
        limit = min(page_size, initial[count_key] - start)
        page = await node.matrict_page(f"/matrict/{kind}/start={start}/limit={limit}")
        check_page(page, initial, previous)
        items = page.get(kind)
        check(
            type(page.get("start")) is int
            and page["start"] == start
            and isinstance(items, list)
            and len(items) == limit
            and type(page.get("next")) is int
            and page["next"] == start + limit,
            "The node returned a missing or repeated private history page.",
        )
        rows.extend(items)
        previous = page
    return rows


def confirmed_block(signed, chain_id, height):
    header = signed.get("header", {})
    commit = signed.get("commit", {})
    check(
        header.get("chain_id") == chain_id
        and str(header.get("height")) == str(height)
        and str(commit.get("height")) == str(height),
        "The signed header does not match the pool checkpoint.",
    )
    block_hash = commit.get("block_id", {}).get("hash")
    check(
        isinstance(block_hash, str) and DIGEST.fullmatch(block_hash.lower()),
        "Invalid signed block hash.",
    )
    return header, block_hash.lower()


async def confirm_root(node, status):
    height, app_hash = status["height"], status["app_hash"]
    header, block_hash = confirmed_block(
        await node.matrict_commit(height), status["chain_id"], height
    )
    # A quiet node may stop after a proof block. Its parent root can already
    # authenticate the sampled state when the two roots are byte-identical.
    if str(header.get("app_hash", "")).lower() == app_hash:
        return block_hash
    deadline = monotonic() + 20
    while True:
        child = await node.matrict_commit(height + 1)
        if child:
            break
        if monotonic() >= deadline:
            raise WalletError(
                "pending_checkpoint", "The next committed header has not arrived. Retry sync."
            )
        await asyncio.sleep(0.5)
    header, _ = confirmed_block(child, status["chain_id"], height + 1)
    check(
        str(header.get("app_hash", "")).lower() == app_hash
        and str(header.get("last_block_id", {}).get("hash", "")).lower() == block_hash,
        "The successor header does not commit the sampled state and parent block.",
    )
    return block_hash


def note_outputs(notes):
    outputs = []
    for index, row in enumerate(notes):
        check(
            isinstance(row, dict)
            and type(row.get("index")) is int
            and row["index"] == index
            and type(row.get("output_index")) is int
            and row["output_index"] in (0, 1)
            and isinstance(row.get("note"), str)
            and isinstance(row.get("delivery"), str),
            "The node returned a missing, duplicate, or invalid pool output.",
        )
        outputs.append(
            {
                "note": row["note"],
                "delivery": {"output_index": row["output_index"], "packet": row["delivery"]},
            }
        )
    return outputs


async def finalized_history(node, network):
    status = await node.matrict_page("/matrict/status")
    scope = pool_scope(status, network)
    check(
        type(status.get("height")) is int and status["height"] > 0, "Missing committed pool height."
    )
    for key in ("note_count", "serial_count"):
        check(
            type(status.get(key)) is int and 0 <= status[key] < 2**32, "Invalid native pool count."
        )
    check(
        isinstance(status.get("app_hash"), str) and DIGEST.fullmatch(status["app_hash"]),
        "Invalid pool application hash.",
    )
    notes = await prefix(node, status, "notes", "note_count", 32)
    serials = await prefix(node, status, "serials", "serial_count", 256)
    check(
        all(isinstance(s, str) and DIGEST.fullmatch(s) for s in serials)
        and len(set(serials)) == len(serials),
        "The node returned an invalid spent serial list.",
    )
    return scope, {
        "height": status["height"],
        "block_hash": await confirm_root(node, status),
        "notes": note_outputs(notes),
        "spent": serials,
    }
