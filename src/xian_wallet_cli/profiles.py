"""Named network, recipient and watched-asset profiles."""

import asyncio
from dataclasses import dataclass
from typing import Annotated, Literal

import typer
from pydantic import TypeAdapter

from .addresses import address_here, remember_strict
from .chain import Rpc, rpc_url
from .domain import Address, Contract, Document, Network, WalletError
from .registry import named_account, xian_name
from .vault import AccountBackup, Name

LOCAL_RPC = "http://127.0.0.1:26657"
networks = typer.Typer(no_args_is_help=True, help="Manage explicitly pinned Xian networks.")
contacts = typer.Typer(no_args_is_help=True, help="Manage the wallet address book.")
tokens = typer.Typer(no_args_is_help=True, help="Manage tokens to show in the portfolio.")


class NetworkProfile(Document):
    name: Name
    url: str
    network: Network
    # A token worth one US dollar. Its DEX pool gives the price of XIAN.
    dollar_token: Contract | None = None


class Contact(Document):
    name: Name
    address: Address


class Token(Document):
    name: Name
    contract: Contract
    network: Network


def resolve_address(
    ctx: typer.Context,
    value: str,
    source: Literal["account", "contact"] = "account",
    *,
    node: Rpc | None = None,
) -> str:
    value = value.strip()
    if value.lower().startswith("xmi1:"):
        raise WalletError(
            "invoice_requires_private_wallet",
            "A private invoice belongs in a file. Use send --private-wallet WALLET "
            "--to INVOICE_FILE.",
        )
    if value.startswith("@"):
        address = asyncio.run(named_account(node or ctx.obj.node(), value[1:]))
        ctx.obj.note(f"{value[1:].strip().lower()} stands for {address}.")
        return address
    if len(value) == 64:
        return TypeAdapter(Address).validate_python(value.lower())
    if source == "contact":
        return find_contact(ctx.obj.store, value).address
    entry = ctx.obj.store.read("account", value, AccountBackup)
    if entry.account.kind == "watch":
        return entry.account.address
    return asyncio.run(address_here(ctx.obj.store, node or ctx.obj.node(), entry))


@dataclass(frozen=True)
class TransferInputs:
    node: Rpc
    sender: str
    recipient: str
    network: Network | None


def transfer_inputs(
    ctx: typer.Context, sender: str, recipient: str, *, reads_chain: bool = False
) -> TransferInputs:
    """Keep the same RPC and bind registry lookups, balances and quotes to the proposal."""
    node = ctx.obj.node()
    reads_name = sender.strip().startswith("@") or recipient.strip().startswith("@")
    network = asyncio.run(node.identity()) if reads_chain or reads_name else None
    return TransferInputs(
        node,
        resolve_address(ctx, sender, node=node),
        resolve_address(ctx, recipient, "contact", node=node),
        network,
    )


def own_addresses(ctx: typer.Context, value: str) -> set[str]:
    """All addresses of an account by name, or just the given one."""
    names = {entry.account.name: entry for entry in ctx.obj.store.entries("account", AccountBackup)}
    return names[value].addresses if value in names else {resolve_address(ctx, value)}


def find_contact(store, name: str) -> Contact:
    try:
        return store.read("contact", name, Contact)
    except WalletError as exc:
        # A mistyped contact must not turn into a stranger who registered that word.
        if exc.code != "record_not_found" or xian_name(name) is None:
            raise
        raise WalletError(
            exc.code, f"No contact named {name}. For the registered name, write @{name}."
        ) from exc


@networks.command()
def add(
    ctx: typer.Context,
    name: str,
    url: str,
    chain_id: Annotated[str, typer.Option()],
    first_block_hash: Annotated[str, typer.Option()],
    strict_accounts: Annotated[
        bool,
        typer.Option(
            "--strict-accounts", help="This network requires new accounts, whatever a node says."
        ),
    ] = False,
    dollar_token: Annotated[
        str | None,
        typer.Option(help="Contract of a token worth one US dollar, to show what XIAN is worth."),
    ] = None,
) -> None:
    """Pin an RPC URL to the expected chain and first-block hash."""
    identity = Network(chain_id=chain_id, first_block_hash=first_block_hash.upper())
    profile = NetworkProfile(
        name=name,
        url=rpc_url(url, allow_https=True),
        network=identity,
        dollar_token=dollar_token,
    )
    ctx.obj.store.add("network", name, profile)
    if strict_accounts:
        remember_strict(ctx.obj.store, chain_id)
    ctx.obj.emit(profile.model_dump())


@networks.command("dollar-token")
def set_dollar_token(
    ctx: typer.Context, name: str, contract: Annotated[str | None, typer.Argument()] = None
) -> None:
    """Set the token worth one US dollar whose DEX pool gives the price of XIAN.

    Without a contract, the network has none again. Only use a token you trust.
    """
    with ctx.obj.store.transaction(write=True) as db:
        row = db.execute(
            "SELECT data FROM records WHERE namespace='network' AND name=?", (name,)
        ).fetchone()
        if row is None:
            raise WalletError("record_not_found", f"No network named {name}.")
        profile = NetworkProfile.model_validate(
            NetworkProfile.model_validate_json(row[0]).model_dump() | {"dollar_token": contract}
        )
        db.execute(
            "UPDATE records SET data=? WHERE namespace='network' AND name=?",
            (profile.model_dump_json(), name),
        )
    ctx.obj.emit(profile.model_dump())


@networks.command("list")
def list_networks(ctx: typer.Context) -> None:
    ctx.obj.emit(
        {"networks": [p.model_dump() for p in ctx.obj.store.entries("network", NetworkProfile)]}
    )


@networks.command()
def remove(ctx: typer.Context, name: str) -> None:
    """Remove an inactive profile while retaining at least one saved profile."""
    with ctx.obj.store.transaction(write=True) as db:
        deleted = db.execute("DELETE FROM records WHERE namespace='network' AND name=?", (name,))
        if not deleted.rowcount:
            raise WalletError("record_not_found", f"No network named {name}.")
        if db.execute("SELECT 1 FROM records WHERE namespace='network' LIMIT 1").fetchone() is None:
            raise WalletError(
                "last_network_profile", "Add another network profile before removing this one."
            )
        active = db.execute(
            "SELECT data FROM records WHERE namespace='settings' AND name='active-network'"
        ).fetchone()
        if active and NetworkProfile.model_validate_json(active[0]).name == name:
            raise WalletError(
                "active_network_profile",
                "Select another profile with network use before removing this one.",
            )
    ctx.obj.emit({"removed": name})


@networks.command()
def use(ctx: typer.Context, name: str) -> None:
    with ctx.obj.store.transaction(write=True) as db:
        record = db.execute(
            "SELECT data FROM records WHERE namespace='network' AND name=?", (name,)
        ).fetchone()
        if record is None:
            raise WalletError("record_not_found", f"No network named {name}.")
        profile = NetworkProfile.model_validate_json(record[0])
        db.execute(
            "INSERT OR REPLACE INTO records VALUES ('settings', 'active-network', ?)",
            (profile.model_dump_json(),),
        )
    ctx.obj.emit(profile.model_dump())


@networks.command()
def check(ctx: typer.Context) -> None:
    """Verify the selected RPC identity."""
    ctx.obj.emit(asyncio.run(ctx.obj.node().identity()).model_dump())


def selected_profile(store, explicit_url: str | None, name: str | None) -> NetworkProfile | None:
    """The network of this command, None for a node without a profile."""
    if name and explicit_url:
        raise WalletError(
            "invalid_options", "Choose a network profile or an explicit loopback RPC."
        )
    if name:
        return store.read("network", name, NetworkProfile)
    if explicit_url:
        return None
    try:
        current = store.read("settings", "active-network", NetworkProfile)
    except WalletError as exc:
        if exc.code != "record_not_found":
            raise
        return None
    return store.read("network", current.name, NetworkProfile)


def resolve_rpc(store, explicit_url: str | None, name: str | None, rpc_type=Rpc):
    profile = selected_profile(store, explicit_url, name)
    if profile is None:
        return rpc_type(explicit_url or LOCAL_RPC)
    return rpc_type(profile.url, expected=profile.network)


def dollar_token_of(store, explicit_url: str | None, name: str | None) -> str:
    profile = selected_profile(store, explicit_url, name)
    if profile is None:
        raise WalletError(
            "dollar_token_missing",
            "The price of XIAN comes from the DEX of a saved network. Add one with "
            "network add … --dollar-token CONTRACT and select it with network use NAME.",
        )
    if profile.dollar_token is None:
        raise WalletError(
            "dollar_token_missing",
            "This network has no dollar token yet. Set a token worth one US dollar with "
            f"network dollar-token {profile.name} CONTRACT.",
        )
    return profile.dollar_token


@contacts.command("add")
def add_contact(ctx: typer.Context, name: str, address: str) -> None:
    if address.startswith("@"):
        address = resolve_address(ctx, address)
    entry = Contact(name=name, address=address.lower())
    ctx.obj.store.add("contact", name, entry)
    ctx.obj.emit(entry.model_dump())


@contacts.command("list")
def list_contacts(ctx: typer.Context) -> None:
    ctx.obj.emit({"contacts": [p.model_dump() for p in ctx.obj.store.entries("contact", Contact)]})


@contacts.command("remove")
def remove_contact(ctx: typer.Context, name: str) -> None:
    ctx.obj.store.remove("contact", name)
    ctx.obj.emit({"removed": name})


@tokens.command("watch")
def watch_token(ctx: typer.Context, name: str, contract: str) -> None:
    network = asyncio.run(ctx.obj.node().identity())
    token = Token(name=name, contract=contract, network=network)
    key = token_key(network, name)
    ctx.obj.store.add("token", key, token)
    ctx.obj.emit(token.model_dump())


@tokens.command("list")
def list_tokens(ctx: typer.Context) -> None:
    ctx.obj.emit({"tokens": [p.model_dump() for p in ctx.obj.store.entries("token", Token)]})


@tokens.command("forget")
def forget_token(ctx: typer.Context, name: str) -> None:
    network = asyncio.run(ctx.obj.node().identity())
    ctx.obj.store.remove("token", token_key(network, name))
    ctx.obj.emit({"removed": name})


def token_key(network: Network, name: str) -> str:
    return f"{network.chain_id}/{network.first_block_hash}/{name}"
