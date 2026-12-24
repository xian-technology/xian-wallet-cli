# Xian Wallet CLI

`xian-wallet` is a terminal wallet for Xian. It combines named accounts,
encrypted recovery backups, portfolio and activity views, and transaction
approval for people and agents. The CLI, Textual interface, and signer service
use the same Xian SDK transaction format.

## Install

Use Python 3.14 and uv on macOS or Linux. From a standalone checkout, run `uv sync --locked` and use
`uv run --locked xian-wallet`. Install the published wallet with uv.

```sh
uv tool install xian-tech-wallet-cli
xian-wallet --help
```

The source checkout can build the matching `@xian-tech/client` 0.6.0 engine
with Git, Node.js 24 and npm. Choose a new local directory.

```sh
sh scripts/install-matrict-engine.sh "$HOME/xian-matrict-sdk"
export PATH="$HOME/xian-matrict-sdk/node_modules/.bin:$PATH"
```

Open `xian-wallet ui` and choose **Private XIAN**, or start with
`xian-wallet private --help`. Use `receive --private-wallet WALLET --out INVOICE`
for a one-time invoice and `send --private-wallet WALLET` to prepare a private
payment. Preview the intent with `--review-only --chi-limit LIMIT`. Creating
the owner-only native proposal then authorizes a relayable record. Keep it
on the owner's machine for fee approval and submission. The verifying node
must serve an enabled MatRiCT+ pool.
[Private XIAN recovery](docs/WALLET.md#private-xian)
If uv reports that its executable directory is outside `PATH`, run
`uv tool update-shell` and open a fresh terminal.

Control the state directory with `--home` or `XIAN_WALLET_HOME`. It defaults
to `$XDG_STATE_HOME/xian-wallet` or `~/.local/state/xian-wallet`.

## Accounts and networks

On a strict network, follow [Hybrid account setup](docs/WALLET.md#hybrid-accounts)
before accepting funds. Only prefund the registration fee at the address
from `account create-hybrid`. A mnemonic account cannot enroll on a strict chain.

On a network that permits classical accounts, start with a mnemonic.

```sh
xian-wallet account create primary
xian-wallet account backup primary --out primary.backup.json
xian-wallet receive primary --qr
xian-wallet ui
```

![The Accounts tab shows a demo balance, public address, and receive QR code](https://raw.githubusercontent.com/xian-technology/xian-wallet-cli/main/docs/screenshots/account-overview.png)

`receive NAME` and the Accounts tab check the selected synced node before
displaying a public receive address or QR. Strict networks require a registered
hybrid account. Confirm you have the matching keys separately, especially for
watch-only accounts. `account list` shows your local address inventory offline.

Use `account restore NAME --mnemonic-file FILE --index INDEX` for the same
mnemonic-derived address as the browser and mobile wallets. Use
`account import-key NAME --key-file FILE` for a previously generated raw
Ed25519 key, `account derive SOURCE NAME --index INDEX` for another account
from the same recovery phrase, and `account watch NAME ADDRESS` for a public
address. `account restore-backup FILE` verifies an encrypted CLI backup before
restoring it. `account export-recovery NAME --out FILE` writes the mnemonic
to an owner-only file for offline storage.

The vault unlocks only for each sensitive operation and prompts for its
password locally. Trusted signer processes can use `--password-file` for
an explicitly provisioned owner-only file. Use a separate OS identity or
host for a signer that serves agents.

The default RPC is `http://127.0.0.1:26657`. For a saved network, obtain the
chain ID and first-block hash from a trusted source. Add it with
`network add NAME URL --chain-id ID --first-block-hash HASH`, then select it
with `network use NAME` or the global `--network NAME` option. Named profiles
allow explicit HTTPS RPCs. The node must be synced and serve block 1.
Once you add a profile, the wallet requires at least one saved profile. To
replace the active profile, add the replacement if needed, select it with
`network use NAME`, then remove the old profile with `network remove NAME`.

The wallet supports native hybrid registration, key rotation, recovery and
reviewed transfers using Ed25519 and ML-DSA-65. Offline approval takes the
encrypted active backup and a separately authenticated copy of the current
registry record.
[Hybrid account setup and commands](docs/WALLET.md#hybrid-accounts)

## Review and send

```sh
xian-wallet contact add recipient "$RECIPIENT_ADDRESS"
xian-wallet prepare --from primary --to recipient --amount 1.25 --out proposal.json
xian-wallet approve proposal.json --account primary --out approval.json --textual
xian-wallet submit proposal.json --approval approval.json
```

![Transfer review showing a demo amount, sender, recipient, network, chi limit, and signing controls](https://raw.githubusercontent.com/xian-technology/xian-wallet-cli/main/docs/screenshots/transaction-review.png)

Use `--token CONTRACT` for a fungible token. `token watch NAME CONTRACT`
adds a token to `portfolio ACCOUNT`. `activity` reads the local approval and
receipt journal. `incoming ACCOUNT --token CONTRACT` scans a page of
BDS-indexed transfers. Use the returned `next_offset` to keep scanning if a
page lacks matches.

Use `call CONTRACT FUNCTION --args ARGS.json` for read-only simulation.
Use `prepare-call` to prepare a typed write. Generic fractional values use
`{"__fixed__":"1.25"}`. The simulator and signing flow share the exact
payload for public calls. Private XIAN records use an explicit local fee budget.
`dex`, `nft`, `message`, `x402`, `private`, and `walletconnect`
provide the product-specific workflows in the [wallet guide](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md).

## Agent approvals

For public transfers, the agent prepares a proposal and submits it to the trusted signer with
`agent request`. The owner reviews it using the Textual inbox or a configured
Telegram bot. The agent then uses `agent fetch` to obtain the signed approval
and submits it with `submit`. Use `grant` to opt into autonomous, revocable
transfers within an account, network, asset, recipient, amount, chi budget,
and expiry. The agent needs the signer socket or an SSH socket forward and
the relevant bearer credential. [Signer setup and examples](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md#agent-approvals)

Put `--json` before the command for one `xian-wallet-cli/v1` result on stdout.
Amounts are decimal strings. Normal usage errors go to stderr.

| Exit | Meaning |
| --- | --- |
| 0 | Command succeeded, or transfer committed successfully |
| 1 | Admission rejection, failed execution, or failed verification |
| 2 | Command, input, approval, file, or RPC error |
| 3 | Final outcome is pending or unknown |

After interruption, use `receipt TX_HASH` or retry the same proposal and
approval. The wallet only signs competing same-nonce proposals through an
explicit owner replacement. Keep the original hash available until one of
the competing transactions is finalized.

## Validation

From a source checkout, use `uv run xian-wallet --help` to run the CLI.

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
node --test tests/walletconnect.test.mjs
```

## License

MIT. The optional WalletConnect transport that `walletconnect setup` installs
is under the [WalletConnect Community License](https://github.com/WalletConnect/walletconnect-monorepo/blob/v2.0/LICENSE.md):
Portions © 2025 Reown, Inc. All Rights Reserved.

## Related Docs

- [Wallet guide](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/WALLET.md)
- [Architecture](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/ARCHITECTURE.md)
- [Backlog](https://github.com/xian-technology/xian-wallet-cli/blob/main/docs/BACKLOG.md)
- [Xian Python SDK](https://github.com/xian-technology/xian-py)
- [Agent wallet skill](https://github.com/xian-technology/xian-ai-skills/blob/main/xian-wallet-cli-skill/SKILL.md)
