"""Launch only an owner-pinned, self-contained private wallet bundle."""

import base64
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .domain import WalletError
from .files import read_private_text


def _check_runtime(node: Path, expected: str) -> None:
    if not node.is_absolute():
        raise ValueError
    fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o022
            or hashlib.file_digest(stream, "sha256").hexdigest() != expected
        ):
            raise ValueError


def _pinned_engine():
    path = Path(os.environ["XIAN_MATRICT_ENGINE"])
    if not path.is_absolute():
        raise ValueError
    data = read_private_text(path, label="private wallet engine", max_bytes=8 * 1024 * 1024)
    if hashlib.sha256(data.encode()).hexdigest() != os.environ["XIAN_MATRICT_ENGINE_SHA256"]:
        raise ValueError
    bundle = json.loads(data)
    node = Path(bundle["node"])
    _check_runtime(node, bundle["node_sha256"])
    return node, bundle["module"], base64.b64decode(bundle["wasm"], validate=True)


def run_engine(request: dict):
    """Stage only verified public code. Keep wallet data in the stdin pipe."""
    try:
        node, module, wasm = _pinned_engine()
        with TemporaryDirectory(prefix="xian-wallet-") as directory:
            script = Path(directory) / "wallet.mjs"
            asset = Path(directory) / "wallet.wasm"
            script.write_bytes(module.encode())
            asset.write_bytes(wasm)
            env = {"XIAN_MATRICT_WASM": str(asset)}
            # Optional helper already requires an independent digest in the verified module.
            for name in ("XIAN_MATRICT_NATIVE", "XIAN_MATRICT_NATIVE_SHA256"):
                if name in os.environ:
                    env[name] = os.environ[name]
            return subprocess.run(
                [str(node), str(script)],
                cwd=directory,
                env=env,
                input=json.dumps(request, separators=(",", ":")).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=180,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise WalletError("engine_timeout", "The local MatRiCT+ engine timed out.") from exc
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise WalletError(
            "engine_unavailable",
            "Check the pinned private wallet engine and Node runtime. "
            "See scripts/install-matrict-engine.sh.",
        ) from exc
