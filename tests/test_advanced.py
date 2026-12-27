import asyncio

import pytest
from xian_py.wallet import Wallet
from xian_py.x402 import verify_xian_x402_payment

from xian_wallet_cli.chain import now
from xian_wallet_cli.chain_apps import message_payload, minimum_output, swap_quote
from xian_wallet_cli.domain import Network, WalletError
from xian_wallet_cli.payments import Offer, payment_url, sign_offer
from xian_wallet_cli.state import Store

NET = Network(chain_id="local-test", first_block_hash="A" * 64)
SENDER = Wallet("19" * 32)
RECIPIENT = Wallet("20" * 32).public_key


def test_x402_recovery_reuses_permit_and_exact_resource(tmp_path, monkeypatch):
    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet

    wallet = HybridWallet(
        account_backup_from_master(create_account_master(NET.chain_id, policy_version=2), "active")
    )
    store = Store(tmp_path / "wallet")
    offer = Offer(
        network=NET,
        url="http://127.0.0.1:8012/report",
        asset="currency",
        amount="0.25",
        pay_to=RECIPIENT,
        settlement="x402_settlement",
        sender=wallet.public_key,
        expires_at=now() + 180,
    )
    proof = sign_offer(store, offer, wallet, 4)
    assert sign_offer(store, offer, wallet, 4) == proof
    assert verify_xian_x402_payment(
        proof, offer.requirements, account_record=wallet.public_record
    ).valid
    other = offer.model_copy(update={"asset": "con_shop"})
    other_proof = sign_offer(store, other, wallet, 4)
    assert other_proof.asset == "con_shop"
    assert not verify_xian_x402_payment(
        other_proof, offer.requirements, account_record=wallet.public_record
    ).valid
    different_resource = offer.model_copy(update={"url": "http://127.0.0.1:8012/other"})
    assert not verify_xian_x402_payment(
        proof, different_resource.requirements, account_record=wallet.public_record
    ).valid
    with pytest.raises(WalletError, match="permit nonce"):
        sign_offer(store, different_resource, wallet, 4)

    # Nobody can use the first permit after its deadline, so it holds no other payment up.
    monkeypatch.setattr("xian_wallet_cli.payments.now", lambda: offer.expires_at)
    later = different_resource.model_copy(update={"expires_at": offer.expires_at + 180})
    later_proof = sign_offer(store, later, wallet, 4)
    assert later_proof.deadline != proof.deadline
    assert sign_offer(store, later, wallet, 4) == later_proof


def test_http_payment_rejects_cleartext_remote_and_url_controls():
    for url in (
        "http://example.test/paid",
        "https://user@example.test/",
        "https://example.test/\npaid",
    ):
        with pytest.raises(WalletError):
            payment_url(url)


def test_message_envelope_matches_existing_wallets_for_unicode():
    signature_input = message_payload("xian-local", SENDER.public_key, "approve snowman ☃")
    assert signature_input == (
        f"\x19Xian Signed Message:\n1\nchain-id:10:xian-local\naccount:64:{SENDER.public_key}"
        "\nmessage:19:approve snowman ☃"
    )


def test_swap_quote_minimum_and_fee_on_transfer_guard():
    class Node:
        def __init__(self, flagged=False):
            self.flagged = flagged

        async def call(self, contract, function, args, **kwargs):
            if function == "pairFor":
                return 7
            assert contract == "con_dex" and args["path"] == [7]
            assert kwargs["sender"] == SENDER.public_key
            return ["1.5", "3.141592653589793238462643383279"]

        async def state(self, contract, field, token):
            return self.flagged

    quote = asyncio.run(swap_quote(Node(), "currency", "con_token", "1.5", SENDER.public_key))
    assert minimum_output(quote["quoted_output"], 100) == "3.110176727053895306078016949446"
    with pytest.raises(WalletError, match="standard transfer"):
        asyncio.run(swap_quote(Node(True), "currency", "con_token", "1.5", SENDER.public_key))


def test_x402_receipt_requires_the_selected_token():
    from xian_py.x402 import PAYMENT_RESPONSE_HEADER, encode_json_header

    from xian_wallet_cli.payments import settlement_response

    receipt = {
        "paymentId": "pay_1234567890abcdef",
        "asset": "con_shop",
        "success": True,
        "transaction": "tx",
    }
    headers = {PAYMENT_RESPONSE_HEADER: encode_json_header(receipt)}
    assert settlement_response(headers, receipt["paymentId"], "currency") is None
    assert settlement_response(headers, receipt["paymentId"], "con_shop")["tx_hash"] == "tx"


def test_x402_checks_the_selected_token_before_reading_its_nonce():
    from xian_wallet_cli.payments import payment_nonce

    class Node:
        async def call(self, contract, function, args):
            assert (contract, function) == ("con_settlement", "supports_token")
            return args == {"token_contract": "con_shop"}

        async def state(self, contract, key, sender):
            assert (contract, key, sender) == ("con_shop", "permit_nonces", SENDER.public_key)
            return 7

    offer = Offer(
        network=NET,
        url="http://127.0.0.1:8012/report",
        asset="con_shop",
        amount="0.25",
        pay_to=RECIPIENT,
        settlement="con_settlement",
        sender=SENDER.public_key,
        expires_at=now() + 180,
    )
    assert asyncio.run(payment_nonce(Node(), offer)) == 7
    plain = offer.model_copy(update={"asset": "con_plain"})
    with pytest.raises(WalletError, match="XSC-002"):
        asyncio.run(payment_nonce(Node(), plain))


@pytest.mark.parametrize("answer", ["dropped", "too large", "HTTP 500", "paid"])
def test_x402_payment_with_a_lost_answer_is_not_called_failed(monkeypatch, answer):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from yarl import URL

    from xian_wallet_cli import payments

    monkeypatch.setattr(payments, "MAX_RESOURCE_BYTES", 100)
    received = []

    async def resource(request):
        received.append(request.headers["PAYMENT-SIGNATURE"])
        if answer == "dropped":
            request.transport.close()
        status = 500 if answer == "HTTP 500" else 200
        return web.Response(status=status, text="x" * (101 if answer == "too large" else 100))

    async def submit():
        app = web.Application()
        app.router.add_get("/report", resource)
        async with TestServer(app) as server:
            return await payments.pay(URL(str(server.make_url("/report"))), "signed permit")

    if answer == "paid":
        status, _, body = asyncio.run(submit())
        assert (status, body) == (200, b"x" * 100)
    else:
        with pytest.raises(WalletError, match="may have gone through.*same approval") as error:
            asyncio.run(submit())
        assert error.value.code == "payment_unconfirmed"
    # The HTTP client may repeat a dropped GET; the same permit runs only once.
    assert set(received) == {"signed permit"}
