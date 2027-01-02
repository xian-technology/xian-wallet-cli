# xian-wallet-cli

[![CI](https://github.com/xian-technology/xian-wallet-cli/actions/workflows/validate.yml/badge.svg)](https://github.com/xian-technology/xian-wallet-cli/actions/workflows/validate.yml)
[![PyPI](https://img.shields.io/pypi/v/xian-tech-wallet-cli.svg)](https://pypi.org/project/xian-tech-wallet-cli/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/xian-technology/xian-wallet-cli/blob/main/LICENSE)

`xian-wallet-cli` is the Xian wallet for the terminal, for people and for AI
agents. It keeps named accounts with encrypted backups, shows balances and
activity, and separates preparing a transaction from approving it, so that an agent
can ask and the owner decides.

Install it from PyPI as
[`xian-tech-wallet-cli`](https://pypi.org/project/xian-tech-wallet-cli/); the
command is `xian-wallet`. The [wallet guide](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md) covers every workflow,
and the [documentation site](https://docs.xian.technology/tools/xian-wallet-cli)
has an introduction. To run nodes and networks, use
[`xian-cli`](https://github.com/xian-technology/xian-cli).

## Overview

```mermaid
flowchart LR
  Agent["Agent or script"] -->|prepare| Proposal["Proposal file"]
  Person["Owner"] -->|prepare| Proposal
  Proposal --> Review["Review: terminal, inbox or Telegram"]
  Review -->|approve| Approval["Signed approval"]
  Grant["Scoped grant"] -->|approve within limits| Approval
  Approval -->|submit| Node["Xian node"]
```

The command line, the full-screen interface (`xian-wallet ui`) and the signer
service all use the transaction format of the
[Python SDK](https://github.com/xian-technology/xian-py).

![The Accounts tab shows a demo balance, public address, and receive QR code](https://raw.githubusercontent.com/xian-technology/xian-wallet-cli/main/docs/screenshots/account-overview.png)

## Quick Start

You need Python 3.14 and [uv](https://docs.astral.sh/uv/) on macOS or Linux.

```bash
uv tool install xian-tech-wallet-cli
xian-wallet --help
```

If uv reports that its executable directory is outside `PATH`, run
`uv tool update-shell` and open a fresh terminal.

Create an account, back it up and open the interface:

```bash
xian-wallet account create primary
xian-wallet account backup primary --out primary.backup.json
xian-wallet receive primary --qr
xian-wallet ui
```

The account is free and ready at once: receive XIAN with it, and send. Its recovery
phrase gives the same address in the browser and mobile wallets. The address appears
once the wallet has reached your network for the first time.

## Accounts

Each command follows `xian-wallet`:

| Command | Purpose |
| --- | --- |
| `account restore NAME --mnemonic-file FILE --index INDEX` | restore the same address as in the browser and mobile wallets, and find the others that were used |
| `account search NAME` | look again for older addresses and used accounts of the recovery phrase |
| `account derive SOURCE NAME --index INDEX` | another account from the same recovery phrase |
| `account import-key NAME --key-file FILE` | import a raw Ed25519 key |
| `account upgrade [NAME] --out FOLDER` | protect an old address with new keys on a network that lists it; see [the guide](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#move-an-old-address-to-new-keys) |
| `account add-keys NAME --active-backup FILE` | take new keys from a file into the vault |
| `account watch NAME ADDRESS` | follow a public address |
| `account restore-backup FILE` | verify and restore an encrypted backup, also the file of the browser or mobile wallet with all its accounts |
| `account backup --all --out FILE` | save all accounts in one encrypted file, which the browser and mobile wallets open too |
| `account export-recovery NAME --out FILE` | write the mnemonic to an owner-only file for offline storage |
| `account list` | show the addresses of your accounts on the selected network |
| `account rename OLD NEW` | change the local name; grants go with it |
| `account remove NAME --backup FILE` | test the backup, then remove the account and its grants from this device |

A network can require accounts that also sign with ML-DSA-65, which quantum computers
can't break. The wallet finds that out by itself and shows the address that works on the
selected network. An older account can then have two; see
[Addresses](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#addresses).

The vault unlocks only for each sensitive operation and asks for its password locally.

## Networks

The default RPC is `http://127.0.0.1:26657`. For a saved network, get the chain ID
and the first-block hash from a trusted source:

```bash
xian-wallet network add NAME URL --chain-id ID --first-block-hash HASH
xian-wallet network use NAME
```

`--network NAME` selects a profile for one command. The node must be synced and
serve block 1. Once you have added a profile, at least one must stay: to replace the
active one, add and select its replacement, then run `network remove NAME`.

## Sending and Calling

```bash
xian-wallet contact add recipient "$RECIPIENT_ADDRESS"
xian-wallet prepare --from primary --to recipient --amount 1.25 --out proposal.json
xian-wallet approve proposal.json --account primary --out approval.json --textual
xian-wallet submit proposal.json --approval approval.json
```

![Transfer review showing a demo amount, sender, recipient, network, chi limit, and signing controls](https://raw.githubusercontent.com/xian-technology/xian-wallet-cli/main/docs/screenshots/transaction-review.png)

- `--amount max` sends the full XIAN balance on a free network. On a paid
  network it leaves enough for the chi budget. The [wallet guide](docs/WALLET.md#public-fees-and-max)
  explains how the estimate, the reservation and the final charge differ.
- `--token CONTRACT` sends a fungible token. `portfolio ACCOUNT` shows XIAN, the
  tokens you added with `token watch NAME CONTRACT`, and other XSC-0001 tokens it
  finds on the address if the node keeps a history.
- `balance ACCOUNT --in EUR` also shows what the XIAN is worth, and so does
  `ui --in EUR`. The price comes from the DEX pool with the network's dollar token,
  which you set with `network dollar-token NAME CONTRACT`; other currencies than the
  dollar also need a rate from `api.frankfurter.dev`.
- `activity` reads the local journal of approvals and receipts.
  `incoming ACCOUNT --token CONTRACT` scans a page of indexed transfers; pass the
  returned `next_offset` to keep scanning.
- `call CONTRACT FUNCTION --args ARGS.json` simulates a read-only call, and
  `prepare-call` prepares a write. Fractional values use `{"__fixed__":"1.25"}`.
- `--to @alice` pays the account that has the registered name `alice`. The proposal
  holds its full address, and every review shows it.
- `staking`, `names`, `dex`, `nft`, `message`, `x402`, `private` and `walletconnect` have their own
  sections in the [wallet guide](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md).

After an interruption, use `receipt TX_HASH` or submit the same proposal and
approval again. The wallet signs a competing proposal with the same nonce only
through an explicit owner replacement; keep the original hash until one of the two
is finalized.

### Staking

```bash
xian-wallet staking validators                  # who you can stake with
xian-wallet staking show primary                # your stake, rewards and what is on its way out
xian-wallet staking stake "$VALIDATOR" 100 --from primary --out step1.json
xian-wallet staking collect "$VALIDATOR" --from primary --out collect.json
xian-wallet staking take-out "$VALIDATOR" 50 --from primary --out out.json
xian-wallet staking fetch 7 --from primary --out fetch.json
```

Each command prepares one proposal, which you approve and submit as above. Staking
takes two: a permission for exactly this amount, then the stake. Run the same
command again for the second. Money you take out is free after the days that the
network sets, usually 14; `staking fetch` then moves it to your balance. The same
steps are in `xian-wallet ui` under **Staking**. See the
[staking workflow](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#staking).

### Private XIAN

Private payments need a local engine, built from the pinned JavaScript SDK with Git,
Node.js 24 and npm. From a source checkout, choose an unused directory:

```bash
sh scripts/install-matrict-engine.sh "$HOME/xian-matrict-sdk"
export XIAN_MATRICT_ENGINE="$HOME/xian-matrict-sdk/wallet-engine.json"
export XIAN_MATRICT_ENGINE_SHA256="PASTE_THE_INSTALLER_DIGEST"
```

Use the SHA-256 printed by the trusted installer. Save it separately from the bundle in your protected local configuration. The CLI ignores wallet executables on `PATH`. It checks the owner-only bundle and the absolute Node executable before each launch. Keep Node, its libraries and installation directories under trusted control. After a runtime or SDK change, rebuild from trusted sources in a new location and approve the new digest. Never recalculate the pin from an existing file at launch or accept a pin from an invoice.

For the experimental [private fee command](docs/WALLET.md#pay-the-fee-from-private-xian)
use the matching **local** sibling `xian-js` checkout. The installer above
pins the published engine. To use the local engine from this repository root,
run the following in a shell with the local CLI installed.

```bash
(cd ../xian-js && npm ci --ignore-scripts && npm run build)
export XIAN_MATRICT_ENGINE="$HOME/xian-local-wallet-engine.json"
XIAN_MATRICT_ENGINE_SHA256=$(node scripts/pack-matrict-engine.mjs ../xian-js "$XIAN_MATRICT_ENGINE")
export XIAN_MATRICT_ENGINE_SHA256
xian-wallet private spend --help
```

For ordinary payments open `xian-wallet ui` and choose **Private XIAN**, or start with
`xian-wallet private --help`. `receive --private-wallet WALLET --out INVOICE` writes
a one-time invoice, and `send --private-wallet WALLET` prepares a payment; preview
it with `--review-only`. The proposal authorizes a record that
others could relay, so keep it on the owner's machine until it is approved and
submitted. The node must serve an enabled MatRiCT+ pool. See
[private XIAN recovery](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#private-xian).

### WalletConnect

If a CLI update changes the transport files, run `xian-wallet walletconnect setup`
again before pairing. WalletConnect checks the site's expected sender against
the paired account.
If a request expires or the session ends while you review it, the wallet
withholds the signature and stops before submission.

## Agent Approvals

An agent prepares a proposal and hands it to the trusted signer with
`agent request`. The owner reviews it in the inbox of `xian-wallet ui` or through a
Telegram bot. The agent gets the signed approval with `agent fetch` and sends it with
`submit`.

`grant` allows autonomous transfers within an account, network, asset, recipient,
amount, chi budget and expiry, and can be revoked. The agent needs the signer socket,
or an SSH forward of it, and its bearer credential. Run a signer that serves agents
under a separate OS identity or on another host; it can use `--password-file` with an
owner-only file. See [signer setup and examples](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#agent-approvals).

### Output for scripts

Put `--json` before the command for one `xian-wallet-cli/v1` result on stdout.
Amounts are decimal strings, and usage errors go to stderr.

| Exit | Meaning |
| --- | --- |
| 0 | command succeeded, or transfer committed successfully |
| 1 | admission rejection, failed execution or failed verification |
| 2 | command, input, approval, file or RPC error |
| 3 | final outcome is pending or unknown |

## Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `--home`, `XIAN_WALLET_HOME` | `$XDG_STATE_HOME/xian-wallet` or `~/.local/state/xian-wallet` | where accounts, networks and the journal are kept |
| `--rpc`, `XIAN_WALLET_RPC` | `http://127.0.0.1:26657` | node to use without a saved network |
| `--network` | the profile chosen with `network use` | network for one command |
| `--json` | off | machine-readable result |

## Principles

- **Preparing is not approving.** Whoever builds a transaction cannot send it without
  the owner's approval or a grant that covers it.
- **What you review is what is signed.** The simulator and the signing flow share the
  exact payload of public calls. Private XIAN uses an explicit local fee budget.
- **Unknown is an outcome.** The wallet reports an unconfirmed transaction as pending
  and does not send it twice.
- **Keys stay local.** Agents get approvals, never keys or passwords.

## Key Directories

- `src/xian_wallet_cli/` — commands, vault, signer service, interface and workflows
- `scripts/` — installer for the private payment engine
- `tests/` — command, vault, approval and WalletConnect coverage
- `docs/` — wallet guide, architecture, backlog and screenshots

## Validation

This checkout pins the unreleased Python SDK under `tool.uv.sources`.
The two `tool.uv.override-dependencies` entries resolve the SDK's sibling
paths to the matching account and runtime packages in standalone checkouts.
After these packages ship on PyPI, remove the temporary source and overrides,
then regenerate `uv.lock`. Keep the private engine revision in
`scripts/install-matrict-engine.sh` aligned with the JS SDK.

```bash
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run pytest
node --test tests/walletconnect.test.mjs
```

`tests/test_account_setup.py` walks every way to an account, from an empty wallet to
a payment: new, recovery phrase, private key, backup file, file of one account, no network.
The other two wallets have the same file. Extend all three when the setup changes.

`uv run --locked xian-wallet --help` runs the wallet from the checkout.

## Related Docs

- [docs/WALLET.md](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md) — every wallet workflow in depth
- [AGENTS.md](https://github.com/xian-technology/xian-wallet-cli/blob/main/AGENTS.md) — guidance for AI agents and contributors
- [docs/ARCHITECTURE.md](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/ARCHITECTURE.md) — components and dependency direction
- [docs/BACKLOG.md](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/BACKLOG.md) — open work and follow-ups
- [Agent wallet skill](https://github.com/xian-technology/xian-ai-skills/blob/main/xian-wallet-cli-skill/SKILL.md) — teaches an AI agent to use this wallet

## License

MIT, see [LICENSE](https://github.com/xian-technology/xian-wallet-cli/blob/main/LICENSE). The optional WalletConnect transport that
`walletconnect setup` installs is under the
[WalletConnect Community License](https://github.com/WalletConnect/walletconnect-monorepo/blob/v2.0/LICENSE.md):
Portions © 2025 Reown, Inc. All Rights Reserved.
