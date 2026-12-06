# Wallet workflows

## Hybrid accounts

Wallet CLI 0.3 installs the Python SDK's HD and hybrid signing support by
default. For this release candidate, use a standalone checkout of the wallet
branch. The lockfile selects the exact SDK and account-library commits.

```sh
uv sync --locked
uv run --locked xian-wallet --help
```

Use `uv run --locked xian-wallet` or the checkout's `.venv/bin/xian-wallet` for
the commands below. Once version 0.3.0 is published, a normal
`uv tool install 'xian-tech-wallet-cli>=0.3.0,<0.4'` brings in the same signing
capabilities.
Generate the master and active backup on the owner's offline machine. Set
`CHAIN_ID` to the intended chain and `REGISTRATION_CHI` from its committed
account policy.

```sh
xian-wallet account create-hybrid --chain-id "$CHAIN_ID" --transition-chi "$REGISTRATION_CHI" --out custody
```

Record the returned address, keep `master.json` offline and use the encrypted
`active.json` on the signing machine. The master can recover both roles.
Fund the new address for its registration fee. On the machine connected to your
own verifying node, relay `registration.json` and export the resulting public
authority. The wallet verifies both role proofs and the self-certifying address
before registration. The first block hash in a named network profile should
come from an independent source.

```sh
xian-wallet account register registration.json --address "$ADDRESS"
xian-wallet account export-authority "$ADDRESS" --out authority.json
xian-wallet prepare --from "$ADDRESS" --to "$RECIPIENT" --amount 1 --out proposal.json
```

Transfer the authority file to the offline wallet through an independently
authenticated channel. Obtain a fresh file after rotation, recovery or a
policy change. A first-block pin identifies the network. Current registry
reads require an honest, synchronized verifying RPC. An offline machine can
recognize rotations it has already seen and needs fresh trusted input to learn
about later ones. Approve locally, then relay only the proposal and approval.

```sh
xian-wallet approve proposal.json --active-backup active.json --authority authority.json --out approval.json
xian-wallet submit proposal.json --approval approval.json
```

The signature on the full proposal binds its network fingerprint, expiry,
estimated cost and maximum cost. A separate signature binds the exact chain
transaction. Submission checks both against the current registered active
keys. Each wallet remembers the strongest policy and latest epoch it has seen
for a sender on that network. Hybrid active backups support reviewed
transaction approval. Agent grants, message signing and external permit
formats still use their own classical authority models.

To change both key pairs, export fresh authority and obtain the next committed
nonce from your verifying node. On the offline machine, authorize either
operation with the current encrypted master or encrypted recovery-role backup.
The backup password must have at least 12 characters. Both operations write
the next encrypted master and active backup before signing. The example assumes the current files live in
`custody/`.

```sh
xian-wallet account change-keys rotate --credential custody/master.json --authority authority.json --nonce "$NEXT_NONCE" --out rotated
xian-wallet account submit-transition rotated/transition.json --address "$ADDRESS"
xian-wallet account export-authority "$ADDRESS" --out rotated-authority.json
```

For recovery, use `account change-keys recover --credential custody/master.json`
with the corresponding current authority, next nonce and new output directory.
Keep both generations of backups until your verifying node reports a successful
receipt and the exported record contains the new keys. Retry the exact signed
transition after a timeout. The account address stays the same. To reconstruct
an active backup from the current master on the offline machine:

```sh
xian-wallet account restore-active --master rotated/master.json --authority rotated-authority.json --out restored-active.json
```

## Automation conventions

Use a wallet home for the trusted signer and a separate one for the agent.
Put global flags such as `--home`, `--network`, and `--json` before the
command. The sender argument accepts a named account or public address.
The recipient accepts a contact or a public address. Use the contract name
as the asset identifier in commands, even when a watchlist entry uses a
friendly display name.

Retain the proposal and approval files until finality. A proposal is a
snapshot of the current nonce, simulation and fee ceiling. Prepare a fresh
proposal for changed parameters or a stale nonce. After an ambiguous RPC
response, resolve the original hash before preparing a replacement.

## Agent approvals

On the trusted signer host, save a random 32-byte hex request token to an
owner-only file with `umask 077`. Provide a dedicated copy to the agent.
Start the signer with a Unix socket in an owner-controlled directory:

```sh
xian-wallet agent serve --socket "$SIGNER_SOCKET" --request-token-file request.token
```

The owner can review new requests from `xian-wallet ui`, or run
`inbox review PROPOSAL_ID --account OWNER`. With a dedicated Telegram bot,
let the owner open the bot's private chat before enabling the connection.
Add `--telegram-token-file BOT_TOKEN`, `--telegram-owner-id USER_ID`,
`--telegram-account OWNER`, and `--password-file PASSWORD_FILE` to
`agent serve` for automatic review. Each Telegram decision is bound to the
authenticated user's private chat and the message for the exact proposal.
For a one-off review, use `inbox telegram PROPOSAL_ID --account OWNER
--token-file BOT_TOKEN --owner-id USER_ID`. Large contract calls can use
the Textual inbox.

On the agent side, point `SIGNER_SOCKET` at an SSH-forwarded copy of the
signer's socket when running under a different identity or on another host:

```sh
xian-wallet --json agent request proposal.json --socket "$SIGNER_SOCKET" --token-file request.token
xian-wallet --json agent fetch "$PROPOSAL_ID" --socket "$SIGNER_SOCKET" --token-file request.token --out approval.json
xian-wallet --json submit proposal.json --approval approval.json
```

Poll `fetch` until the status is `approved` or `declined`, or the proposal
expires. The request token gives access to the inbox for that service,
including its signed handoffs. Use a dedicated signer instance for an agent
trust group, and share the grant credential only with the authorized agent.

For unattended recurring transfers, the owner runs:

```sh
xian-wallet --network local grant create payroll --account primary \
  --recipient "$RECIPIENT" --contract currency --tx-limit 1.25 --total-limit 10 \
  --max-chi 1000 --total-chi 10000 --seconds 3600 --out payroll.token
```

Run the signer with `--password-file` to enable grant signing. Give the agent
only the grant token, which works with `agent authorize payroll PROPOSAL
--socket SOCKET --token-file payroll.token --out approval.json`.
`grant list` shows used amount and chi. `grant revoke payroll` stops future
signing. A previously issued approval remains relayable by anyone holding
it, and the chain consumes its nonce once. Budgets charge at signing time,
so an unsubmitted or failed transaction still counts against the grant.

The owner can sign a competing proposal with `approve --replaces OLD_HASH`
after resolving the old receipt. Both signed transactions can be relayed,
and only one can consume the nonce. Keep that operation owner-controlled.

## DEX and NFTs

`dex quote TOKEN_IN TOKEN_OUT AMOUNT --from ACCOUNT` quotes an exact-input
single-pair swap. Use `dex allowance TOKEN_IN AMOUNT --from ACCOUNT --out
allowance.json` to review the amount the router can spend. An amount of zero
revokes that on-chain allowance. After the allowance finalizes, use
`dex prepare TOKEN_IN TOKEN_OUT AMOUNT --from ACCOUNT --to RECIPIENT
--slippage-bps BPS --out swap.json`. Its preview includes the exact amount,
minimum output, recipient, pair and deadline. The current flow uses
standard-transfer tokens on the direct router pair.

Use `nft inspect COLLECTION TOKEN_ID` to read ownership and metadata.
`nft transfer COLLECTION TOKEN_ID --from ACCOUNT --to RECIPIENT --out
nft.json` uses the same approval flow as a fungible transfer.

## Message signing and WalletConnect

`message sign MESSAGE_FILE --account ACCOUNT --out signature.json` displays
the UTF-8 message and signs the browser-compatible Xian chain/account
envelope. `message verify MESSAGE_FILE signature.json` verifies it locally.

Install the optional transport with `walletconnect setup` on Node.js 22 or
later, set `XIAN_WALLETCONNECT_PROJECT_ID` to your Reown project ID, and
run `walletconnect pair --account ACCOUNT --network PROFILE`. Pairing
requests identify scope, chain and account. Terminal confirmation is
required to connect and to sign each write. The app pairs for one selected
chain and account. The scope includes account reads, message signing, and
preparing, signing or sending transactions and contract calls. Ctrl+C
disconnects the active sessions.

## x402 payments

Use `x402 quote URL --from ACCOUNT --to PAYEE --asset TOKEN
--max-amount AMOUNT --settlement CONTRACT --out offer.json` to fetch an
exact HTTP 402 challenge. The command matches the payee, chain, asset,
amount ceiling, settlement contract and exact HTTPS or loopback resource.
Approve with `x402 approve offer.json --account ACCOUNT --out payment.json`.
The agent runs `x402 submit offer.json payment.json --out response.data`.
The same signed payment ID can be retried if the resource response is lost.
This flow uses GET resources and the SDK's Xian x402 v2 exact profile.

## Private XIAN

On a network that enables `xian-matrict-n50-v1`, native XIAN can enter
the `con_native_shielded_pool` escrow. A private wallet has its own encrypted
backup. The public fee-paying account signs each outer transaction. Its address
and network connection are visible. Deposits disclose their amount and
withdrawals disclose their amount and public destination.

Build the pinned `@xian-tech/client` 0.5.0 engine using the
[source installation instructions](../README.md#install) and keep its
`xian-matrict-wallet` executable on PATH. The executable loads the packaged
WASM prover locally. Select a profile pinned to your own verifying node.
The node must enable transaction simulation to prepare an allowance or pool
call. Operators can enable `simulation_enabled` on a private RPC endpoint.
The backend scans the full committed note and serial lists, with bounded
pages and checks against CometBFT headers. The full node supplies application
state. Saving a first-block hash alone does not authenticate arbitrary RPC
answers. Proof generation and decryption use the owner's machine.

Amounts are integer atoms. 100,000,000 atoms equal one XIAN. For a one-XIAN
deposit by `primary`, run the following commands in order. Approve, submit
and wait for a successful receipt for the allowance before preparing the
deposit. Use the ordinary approval and submission workflow for each proposal.

```sh
xian-wallet shielded create --out private.wallet
xian-wallet shielded allowance --from primary --amount 100000000 --out allowance.json
# Approve, submit and confirm allowance.json.
xian-wallet shielded prepare deposit private.wallet --from primary \
  --amount 100000000 --out deposit.json
# Approve, submit and confirm deposit.json.
xian-wallet shielded balance private.wallet
```

The recipient runs `shielded invoice private.wallet --out receive.xmi` and
sends the public, single-use invoice to the payer over an authenticated channel.
The payer runs `shielded prepare transfer PRIVATE_WALLET --from SPONSOR
--amount ATOMS --to receive.xmi --out payment.json`. A withdrawal uses
`shielded prepare withdraw PRIVATE_WALLET --from SPONSOR --amount ATOMS
--to PUBLIC_ADDRESS --out withdrawal.json`. A spend requires two owned inputs
and 50 candidate pairs from the finalized pool. The public on-chain set and
usage patterns determine the practical anonymity available.

The owner reviews the private payment locally. Offline approval binds the pool
ID, public record bytes, sender, network, nonce and maximum chi. For a deposit
or withdrawal, the wallet decodes the public amount and withdrawal destination
from those bytes. Only a successful committed receipt transfers funds. Recover
an uncertain submission by hash before preparing another spend.

Copy the encrypted backup to secure storage and keep its password separately.
`shielded restore BACKUP --out restored.wallet` checks the password and pool.
`shielded sync restored.wallet` scans the committed public history and discovers
funds, including notes received after the backup was taken. `shielded balance`
also syncs. The owner needs a verifying node retaining the pool state and its
checkpoint header. Both commands update the backup atomically. Use
`--password-file` with a mode-0600 file for trusted headless workflows.

### Historical note recovery

Use `uv tool install 'xian-tech-wallet-cli[legacy-archive]'` for the historical
reader. On the original network, `shielded archive import-seed CONTRACT
--seed-file SEED --out snapshot.json` imports an existing legacy or version 3
ML-KEM seed. `shielded archive sync SNAPSHOT --out refreshed.json` scans
that contract's indexed receipt outputs in their original slots.
`shielded archive export-recovery SNAPSHOT --out SEED` exports its seed to a
new owner-only file. Historical archives and native private XIAN wallets have
separate keys, formats and balances.
