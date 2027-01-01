"""Verify inclusion of exact public pool fields in the V4 committed state tree."""

import base64
import hashlib
import json

from .domain import NATIVE_POOL, WalletError


def digest(tag, *parts):
    return hashlib.sha256(b"xian-state-root-v4:" + tag + b"".join(parts)).digest()


def sized(data):
    return len(data).to_bytes(8, "big") + data


def verify(root, key, value, path):
    try:
        if not isinstance(path, str) or len(path) > 10924:
            raise ValueError
        siblings = base64.b64decode(path, validate=True)
        if (
            len(siblings) % 32
            or len(siblings) > 256 * 32
            or base64.b64encode(siblings).decode() != path
        ):
            raise ValueError
    except ValueError as exc:
        raise WalletError("invalid_pool_history", "Malformed pool proof.") from exc
    name = key.encode()
    stored = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    direction = digest(b"path:", name)
    node = digest(b"leaf:", sized(name), sized(stored))
    for offset in range(len(siblings) - 32, -1, -32):
        depth = offset // 32
        other = siblings[offset : offset + 32]
        right = direction[depth // 8] & (128 >> (depth % 8))
        node = digest(b"node:", other, node) if right else digest(b"node:", node, other)
    if node.hex() != root:
        raise WalletError("invalid_pool_history", "Invalid pool state proof.")


def verify_entries(page, entries):
    paths = page.get("proofs")
    if not isinstance(paths, list) or len(paths) != len(entries):
        raise WalletError("invalid_pool_history", "Missing pool proofs.")
    for (key, value), path in zip(entries, paths, strict=True):
        verify(page["app_hash"], key, value, path)


def verify_status(status):
    verify_entries(
        status,
        [
            ("__runtime_features.matrict", True),
            ("__matrict_pool_id", status["pool_id"]),
            (NATIVE_POOL + ".note_count", status["note_count"]),
            (NATIVE_POOL + ".serial_count", status["serial_count"]),
        ],
    )


def verify_page(page, kind, start, items):
    fields = []
    for index, row in enumerate(items, start):
        if kind == "serials":
            fields.append((f"{NATIVE_POOL}.serial_index:{index}", row))
        else:
            fields.extend(
                [
                    (f"{NATIVE_POOL}.notes:{index}", row["note"]),
                    (f"{NATIVE_POOL}.deliveries:{index}", row["delivery"]),
                ]
            )
    verify_entries(page, fields)
