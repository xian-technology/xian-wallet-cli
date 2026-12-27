from types import SimpleNamespace

import pytest

# The journal of a wallet that has not sent anything yet.
NOTHING_SENT = SimpleNamespace(entries=lambda *_: [])


@pytest.fixture(autouse=True)
def isolated_wallet_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAN_WALLET_HOME", str(tmp_path / "isolated-state"))
