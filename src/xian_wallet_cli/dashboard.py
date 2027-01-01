"""Textual wallet overview and owner-operated approval inbox."""

import asyncio

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, OptionList, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option
from xian_py.exception import XianException

from .activity import Activity
from .addresses import address_here, look
from .agent_cli import signed_decision
from .chain import now
from .domain import WalletError
from .permissions import Request
from .presentation import address_qr, primary_detail, rows, visible
from .private_cli import WORKFLOWS
from .registry import primary_name
from .review_facts import NAME_SECONDS, Facts, read_facts
from .staking import xian
from .staking_cli import choices, overview_lines, read_free_stake, read_stake
from .vault import AccountBackup


class InboxReview(ModalScreen[bool]):
    CSS = """
    InboxReview { align: center bottom; background: #000000; }
    InboxReview VerticalScroll { border: round #4d7f00; padding: 1 2; height: 1fr; }
    InboxReview Horizontal { height: 3; }
    InboxReview Static { height: auto; margin-bottom: 1; }
    InboxReview Input { margin: 0 1; }
    #approve { background: #adff2f; color: #000000; }
    #review-error { color: #ff6868; }
    """

    def __init__(self, store, item: Request, account: AccountBackup, facts: Facts | None = None):
        super().__init__()
        self.store, self.item, self.account, self.facts = store, item, account, facts

    def compose(self) -> ComposeResult:
        plan = self.item.proposal
        with VerticalScroll():
            yield Static(Text(primary_detail(plan), style="bold #adff2f", overflow="fold"))
            for label, value in rows(plan, self.facts):
                yield Static(Text(f"{label}\n{value}", overflow="fold"))
            yield Static(Text(f"First block\n{plan.network.first_block_hash}", overflow="fold"))
            yield Static(Text(f"Proposal\n{plan.proposal_id}", overflow="fold"))
            yield Static("", id="review-error")
        yield Input(placeholder="Vault password", password=True, id="vault-password")
        with Horizontal():
            yield Button("Approve and sign", id="approve")
            yield Button("Back", id="back")

    @on(Button.Pressed, "#back")
    def close_review(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#approve")
    def start_signing(self) -> None:
        field = self.query_one(Input)
        password = field.value
        field.value = ""
        self.set_signing(True)
        self.app.run_worker(
            lambda: self.sign(password),
            name="sign-proposal",
            description="Sign the reviewed envelope",
            thread=True,
            exclusive=True,
            exit_on_error=False,
        )

    def set_signing(self, signing: bool) -> None:
        for button in self.query(Button):
            button.disabled = signing

    def sign(self, password: str) -> None:
        try:
            result = signed_decision(
                self.store, self.app.node_factory, self.item.proposal, self.account, password
            )
        except (WalletError, OSError) as error:
            self.app.call_from_thread(self.show_sign_error, str(error))
        else:
            self.app.call_from_thread(self.dismiss, result.status == "approved")

    def show_sign_error(self, error: str) -> None:
        self.set_signing(False)
        self.query_one("#review-error", Static).update(Text(visible(error)))


async def shown_name(node_factory, address: str) -> str:
    try:
        async with asyncio.timeout(NAME_SECONDS):
            name = await primary_name(node_factory(), address)
    except WalletError, XianException, OSError:
        name = None
    return f" · @{name}" if name else ""


class WalletApp(App):
    TITLE = "Xian Wallet"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [("q", "quit", "Quit")]
    CSS = """
    Screen { background: #000000; color: #ffffff; }
    #brand { color: #adff2f; text-style: bold; padding: 1 2; }
    TabPane { padding: 0 2; }
    OptionList { height: auto; max-height: 10; border: round #4d7f00; }
    #private-actions, #staking-actions { max-height: 12; }
    .details { height: auto; margin: 1 0; }
    VerticalScroll { height: 1fr; }
    """

    def __init__(self, store, node_factory, value=None):
        """`value` tells what an amount of XIAN is worth, if the person asked for that."""
        super().__init__()
        self.value = value
        self.store, self.node_factory = store, node_factory
        self.inbox_digest: tuple = ()
        self.staking_choices: list = []
        self.accounts = {p.account.name: p for p in store.entries("account", AccountBackup)}

    def account_options(self) -> list[Option]:
        return [Option(Text(name), id=name) for name in self.accounts]

    def compose(self) -> ComposeResult:
        yield Label("Xian Wallet", id="brand")
        with TabbedContent():
            with TabPane("Accounts", id="accounts-tab"):
                with VerticalScroll():
                    yield OptionList(*self.account_options(), id="accounts")
                    caption = "Select an account to view its address and balance."
                    if not self.accounts:
                        caption = "Create or restore an account with xian-wallet account."
                    yield Static(caption, id="account-detail", classes="details")
            with TabPane("Staking", id="staking-tab"):
                with VerticalScroll():
                    yield OptionList(*self.account_options(), id="staking-accounts")
                    yield Static(
                        "Stake XIAN with a validator, one of the computers that run the network, "
                        "and get a part of the fees people pay. Select an account.",
                        id="staking-detail",
                        classes="details",
                    )
                    yield OptionList(id="staking-actions")
            with TabPane("Private XIAN", id="private-tab"):
                with VerticalScroll():
                    yield Static(
                        "Private balance and invoices on your selected network.", classes="details"
                    )
                    yield OptionList(
                        *(Option(label, id=key) for key, label in WORKFLOWS.items()),
                        id="private-actions",
                    )
                    yield Static(
                        "Public fee payer. Deposits and withdrawals show their amount.",
                        classes="details",
                    )
            with TabPane("Activity", id="activity-tab"):
                with VerticalScroll():
                    yield Static(self.activity_text(), id="activity", classes="details")
            with TabPane("Approvals", id="inbox-tab"):
                yield OptionList(id="inbox")
                yield Static("Select a pending proposal to review it.", classes="details")
        yield Footer()

    @on(OptionList.OptionSelected, "#private-actions")
    def select_private_workflow(self, event: OptionList.OptionSelected) -> None:
        self.exit(event.option_id)

    @on(OptionList.OptionSelected, "#staking-accounts")
    @work(exclusive=True, group="staking")
    async def show_stake(self, event: OptionList.OptionSelected) -> None:
        entry = self.accounts[event.option_id]
        account = entry.account
        detail = self.query_one("#staking-detail", Static)
        actions = self.query_one("#staking-actions", OptionList).clear_options()
        self.staking_choices = []
        detail.update(Text(f"{account.name} · Loading your stake…"))
        try:
            node = self.node_factory()
            address = await address_here(self.store, node, entry)
            overview, received = await read_stake(node, address)
        except (WalletError, XianException, OSError) as error:
            detail.update(Text(f"Your stake could not be loaded. {visible(error)}"))
            return
        lines = [account.name, *overview_lines(overview, received)]
        detail.update(Text("\n".join(lines), overflow="fold"))
        found = choices(overview, account.name)
        self.staking_choices = [choice for _, choice in found]
        actions.add_options(Option(Text(label)) for label, _ in found)

    @on(OptionList.OptionSelected, "#staking-actions")
    def select_staking_step(self, event: OptionList.OptionSelected) -> None:
        self.exit(self.staking_choices[event.option_index])

    def activity_text(self) -> Text:
        rows = sorted(
            self.store.entries("activity", Activity),
            key=lambda row: row.timestamp,
            reverse=True,
        )
        return Text(
            "\n".join(
                f"{row.status} · {row.contract}.{row.function}\n{row.tx_hash}" for row in rows
            )
            or "No locally tracked transactions.",
            overflow="fold",
        )

    def replace_inbox(self, items: list[Request]) -> None:
        inbox = self.query_one("#inbox", OptionList)
        selected = inbox.highlighted_option
        rows = [
            Option(
                Text(f"{item.status} · {primary_detail(item.proposal)}"),
                id=item.proposal.proposal_id,
            )
            for item in items
        ]
        inbox.set_options(rows)
        if selected is None:
            inbox.action_first()
        else:
            # A new request may sort ahead of the one the owner was reviewing.
            inbox.highlighted = next(
                (index for index, row in enumerate(rows) if row.id == selected.id), None
            )

    async def worth(self, amount: str) -> str:
        if self.value is None:
            return ""
        try:
            return f" ≈ {await self.value(amount)}"
        except WalletError as error:
            return f"\n{error}"
        except XianException, OSError:
            return "\nThe price of XIAN could not be loaded."

    @on(OptionList.OptionSelected, "#accounts")
    @work(exclusive=True)
    async def show_account(self, event: OptionList.OptionSelected) -> None:
        entry = self.accounts[event.option_id]
        account = entry.account
        detail = self.query_one("#account-detail", Static)
        detail.update(Text(f"{account.name} · Checking receive address…"))
        try:
            row = (await look(self.store, self.node_factory(), [entry])).row(entry)
        except WalletError as error:
            detail.update(Text(f"{account.name}\n{visible(error)}", overflow="fold"))
            return
        address, note = row["address"], row.get("note")
        if address is None:
            detail.update(Text(f"{account.name}\n{note}", overflow="fold"))
            return
        receive = f"{address}\n{address_qr(address)}"
        if note:
            receive = f"{note}\n{receive}"
        if other := row.get("other_address"):
            receive += f"\nOther address of this account\n{other}"
        try:
            amount = await self.node_factory().balance(address)
        except WalletError, XianException, OSError:
            balance = "RPC balance unavailable"
        else:
            balance = f"{amount} XIAN{await self.worth(amount)}"
        name = await shown_name(self.node_factory, address)
        try:
            free = await read_free_stake(self.node_factory(), address)
        except WalletError, XianException, OSError:
            free = "0"
        if free != "0":
            balance += (
                f"\n{xian(free)} are free. You took this stake out. "
                "Move it to your wallet in Staking."
            )
        detail.update(Text(f"{account.name}{name} · {balance}\n{receive}", overflow="fold"))

    @on(OptionList.OptionSelected, "#inbox")
    @work(exclusive=True, group="inbox")
    async def open_inbox(self, event: OptionList.OptionSelected) -> None:
        item = self.store.read("request", event.option_id, Request)
        if item.status != "awaiting_approval" or item.proposal.expires_at <= now():
            self.notify("This proposal is no longer awaiting approval.")
            return
        for account in self.accounts.values():
            if account.signs_for(item.proposal.sender):
                facts = await read_facts(self.node_factory, item.proposal)
                self.push_screen(InboxReview(self.store, item, account, facts), self.refresh_inbox)
                return
        self.notify(
            "Import the sender's signing account to approve this proposal.", severity="warning"
        )

    def on_mount(self) -> None:
        self.refresh_inbox(False)
        self.set_interval(2, self.sync_views)

    def sync_views(self) -> None:
        # The timer also runs while the app starts and closes, without some of the lists.
        shown = self.query("#inbox") and self.query("#activity")
        if not shown or isinstance(self.screen, InboxReview):
            return
        self.refresh_inbox(False)
        self.query_one("#activity", Static).update(self.activity_text())

    def refresh_inbox(self, signed: bool) -> None:
        items = self.store.entries("request", Request)
        digest = tuple((item.proposal.proposal_id, item.status) for item in items)
        if digest != self.inbox_digest:
            self.replace_inbox(items)
            self.inbox_digest = digest
        if signed:
            self.notify("Signed approval is available to the agent.")
