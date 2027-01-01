from types import SimpleNamespace

import pytest

# The journal of a wallet that has not sent anything yet.
NOTHING_SENT = SimpleNamespace(entries=lambda *_: [])


def paid_policy(rate=500):
    return {"tx_fee_mode": "paid_metered", "chi_rate": rate, "max_tx_chi": 200_000}


class OldNetwork:
    """The part of a node that says: this network has no strict accounts."""

    url, expected = "http://127.0.0.1:1", None

    async def state(self, contract, variable, *_keys):
        assert (contract, variable) == ("_accounts", "policy")
        return None


@pytest.fixture(autouse=True)
def isolated_wallet_home(tmp_path, monkeypatch):
    # Commands that ask the network must not find a node that happens to run here.
    monkeypatch.setattr("xian_wallet_cli.profiles.LOCAL_RPC", "http://127.0.0.1:1")
    monkeypatch.setenv("XIAN_WALLET_HOME", str(tmp_path / "isolated-state"))
