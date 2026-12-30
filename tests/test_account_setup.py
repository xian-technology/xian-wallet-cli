"""Every way to an account, from an empty wallet to a payment. Only the network is a stand-in.

The browser wallet (apps/wallet-extension/tests/account-setup.spec.ts) and the phone wallet
(src/__tests__/account-setup.test.tsx) walk the same ways to the same addresses. An old account on
its way to new keys, with everything that can go wrong there, is in test_replaced_keys.py."""

import pytest
from test_new_accounts import OLD, PHRASE, VECTOR, document_of, strict_wallet  # noqa: F401
from test_replaced_keys import draft_for
from xian_py.account import AccountWallet
from xian_py.wallet import Wallet

FIRST, SECOND = (account["address"] for account in VECTOR["accounts"][:2])
KEY = "11" * 32
KEY_ADDRESS = Wallet(KEY).public_key


@pytest.fixture(name="setup")
def empty_wallet(wallet, monkeypatch):
    """A wallet without accounts, and the files that somebody has beside it."""

    def file(name, text):
        path = wallet.path / name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def works(address, name="me"):
        """What every way has to end with: the account is listed, and its password lets it pay."""
        assert address in {row["address"] for row in wallet.run("account", "list")["accounts"]}
        assert wallet.send(name)["status"] == "completed"
        assert document_of(wallet.chain.sent[-1])["payload"]["sender"] == address

    def words():
        wallet.make("export-recovery", "me", "--out", wallet.path / "words")
        return (wallet.path / "words").read_text()

    def elsewhere():
        """The same person at a computer where the wallet is new."""
        monkeypatch.setattr(wallet.store, "home", wallet.path / "elsewhere")
        assert wallet.run("account", "list")["accounts"] == []

    vars(wallet).update(file=file, works=works, words=words, elsewhere=elsewhere)
    return wallet


def test_a_new_account_is_the_one_of_its_words(setup):
    made = setup.make("create", "me")
    setup.works(made["address"])
    file = setup.file("phrase", setup.words())
    setup.elsewhere()
    assert setup.make("restore", "me", "--mnemonic-file", file)["address"] == made["address"]
    setup.chain.sent.clear()
    setup.works(made["address"])


@pytest.mark.parametrize(
    "words",
    [
        PHRASE,
        "  " + PHRASE.upper().replace(" ", " \n ") + "\n",
        # 24 words
        "legal winner thank year wave sausage worth useful " * 2
        + "legal winner thank year wave sausage worth title",
    ],
    ids=["12", "typed-freely", "24"],
)
def test_an_account_comes_back_from_its_words(setup, words):
    made = setup.make("restore", "me", "--mnemonic-file", setup.file("phrase", words))
    phrase = " ".join(words.lower().split())
    assert made["address"] == AccountWallet.from_mnemonic(phrase).public_key
    assert (made["address"] == FIRST) is (phrase == PHRASE)
    setup.works(made["address"])


def test_more_accounts_come_from_the_same_words(setup):
    setup.restore()
    assert setup.make("derive", "me", "savings", "--index", 1)["address"] == SECOND
    setup.works(SECOND, "savings")


def test_a_private_key_brings_its_account_back_on_a_network_that_takes_one(setup):
    setup.chain.policy = None
    setup.make("import-key", "me", "--key-file", setup.file("key", KEY))
    setup.works(KEY_ADDRESS)


def test_a_private_key_that_is_of_no_use_here_leads_to_an_account_that_is(setup):
    made = setup.make("import-key", "old", "--key-file", setup.file("key", KEY))
    assert made["address"] is None and "Create a new account" in made["note"]
    setup.works(setup.make("create", "me")["address"])


def test_a_backup_of_one_account_brings_it_back(setup):
    setup.restore()
    file = setup.path / "one.json"
    setup.run("account", "backup", "me", "--out", file)
    setup.elsewhere()
    setup.make("restore-backup", file)
    setup.works(FIRST)


def test_a_backup_of_the_wallet_brings_every_account_back(setup):
    setup.restore()
    setup.make("derive", "me", "savings", "--index", 1)
    file = setup.path / "all.json"
    setup.make("backup", "--all", "--out", file)
    setup.elsewhere()
    wrong = ("--backup-password-file", setup.path / "other")
    assert setup.make("restore-backup", file, *wrong, code=2)["code"] == "invalid_backup"
    setup.make("restore-backup", file)
    setup.works(FIRST)
    setup.works(SECOND, "savings")


@pytest.mark.parametrize("others", [0, 1])
def test_the_file_of_one_account_brings_it_back(setup, others):
    if others:
        setup.make("create", "first")
    folder = setup.path / "keys"
    setup.chain.records[OLD] = draft_for(OLD, folder)
    # This is the file that the browser and the phone wallet save.
    setup.make("add-keys", "me", "--active-backup", folder / "master.json")
    setup.works(OLD)


def test_an_account_whose_keys_were_changed_comes_back_from_words_and_file(setup):
    folder = setup.path / "keys"
    setup.chain.records[FIRST] = draft_for(FIRST, folder, 1)
    setup.restore()
    assert setup.approve(setup.prepare(), code=2)["code"] == "keys_replaced"
    setup.make("add-keys", "me", "--active-backup", folder / "master.json")
    setup.works(FIRST)


def test_an_account_can_be_made_before_the_network_answers(setup):
    setup.chain.up = False
    made = setup.make("create", "me")
    assert setup.run("receive", "me")["address"] == made["address"]
    setup.chain.up = True
    setup.works(made["address"])


@pytest.mark.parametrize(
    ("way", "option", "text", "code"),
    [
        ("restore", "--mnemonic-file", PHRASE.replace("yellow", "legal"), "invalid_account_secret"),
        ("import-key", "--key-file", KEY[1:], "invalid_account_secret"),
        ("restore-backup", None, "{}", "invalid_input"),
    ],
)
def test_what_is_wrong_is_refused_and_nothing_is_made_of_it(setup, way, option, text, code):
    file = setup.file("wrong", text)
    refused = setup.make(way, *(["me", option] if option else []), file, code=2)
    assert refused["code"] == code
    assert setup.run("account", "list")["accounts"] == []
