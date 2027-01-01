"""Small independent V4 tree for synthetic SDK deposits."""

import base64
import json
from hashlib import sha256

POOL = "con_native_shielded_pool"


def digest(domain, *parts):
    return sha256(b"xian-state-root-v4:" + domain + b"".join(parts)).digest()


def part(data):
    return len(data).to_bytes(8, "big") + data


def vectors(pool_id, notes):
    state = {
        "__runtime_features.matrict": True,
        "__matrict_pool_id": pool_id,
        POOL + ".note_count": len(notes),
        POOL + ".serial_count": 0,
    }
    for i, row in enumerate(notes):
        state[f"{POOL}.notes:{i}"] = row["note"]
        state[f"{POOL}.deliveries:{i}"] = {
            "output_index": row["output_index"],
            "packet": row["delivery"],
        }
    paths = {k: int.from_bytes(digest(b"path:", k.encode()), "big") for k in state}
    proof = dict.fromkeys(state, "")

    def branch(keys, depth):
        if not keys:
            return digest(b"empty")
        if len(keys) == 1:
            k = keys[0]
            return digest(
                b"leaf:",
                part(k.encode()),
                part(json.dumps(state[k], separators=(",", ":")).encode()),
            )
        sides = [[k for k in keys if (paths[k] >> (255 - depth)) & 1 == b] for b in (0, 1)]
        hashes = [branch(side, depth + 1) for side in sides]
        for b, side in enumerate(sides):
            for k in side:
                proof[k] = hashes[1 - b].hex() + proof[k]
        return digest(b"node:", *hashes)

    return branch(list(state), 0).hex(), [
        base64.b64encode(bytes.fromhex(p)).decode() for p in proof.values()
    ]
