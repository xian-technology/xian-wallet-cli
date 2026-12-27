# Wallet workflows

## Hybrid accounts

The terminal wallet installs the Python SDK's HD and hybrid signing support by
default. From a standalone checkout, use the lockfile to select the matching
SDK and account-library commits.

```sh
uv sync --locked
uv run --locked xian-wallet --help
```

Use `uv run --locked xian-wallet` or the checkout's `.venv/bin/xian-wallet` for
the commands below.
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
xian-wallet account watch primary "$ADDRESS"
xian-wallet receive primary --qr
xian-wallet prepare --from "$ADDRESS" --to "$RECIPIENT" --amount 1 --out proposal.json
```

Public receive and the dashboard query the selected synced node. Under
strict policy, an unregistered address cannot spend and the wallet withholds
its receive address and QR. A watch entry only tracks the address. Verify
custody against the exported record before accepting funds. Use
`account list` for offline inventory without a registration check.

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
estimated cost and maximum cost. It is signed with the active keys in the
signing role `wallet_approval`, so it never verifies as a transaction.
Approvals made by earlier wallet versions are refused; approve the proposal
again. A separate signature binds the exact chain transaction. Submission checks both against the current registered active
keys. Each wallet remembers the strongest policy and latest epoch it has seen
for a sender on that network. Hybrid active backups support reviewed
transaction approval. XSC-002 account permits and x402 payments are hybrid
`contract_proof` proofs signed with the active keys. Agent grants and message
signing still use their own classical authority models.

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

## Rename or remove an account

`account rename OLD NEW` changes the name on this device and asks for the vault
password, because the name is sealed together with the key. Grants of the account go
with it. Older backups keep working and restore the old name.

`account remove NAME --backup FILE` first unlocks the backup and compares its
address, then removes the account and its grants. A backup can have another password
than the vault. Without a tested backup the command stops with `backup_required`.
If you really want to lose the account, use `--without-backup ADDRESS` with its full
address. The record of what was sent stays on the device.

## Move an old address to new keys

A network that takes over balances of an earlier network lists the old addresses.
Each of them can register new keys once, with the old private key or recovery phrase,
until the validators close this. The address and its balance stay the same.

```sh
xian-wallet --network NAME account upgrade --out my-new-keys
```

The wallet asks for the old key or phrase and for a new password. For a phrase it tries
the addresses that the browser and mobile wallets and the Python SDK ever made from it.
If several of them are listed, choose one with `--address` and use a new folder for each.

The command writes the new keys to `my-new-keys/master.json`, encrypted, opens the file
again and only then asks whether to send. Copy the file to a second place first. The
upgrade costs what the network has set, and is refused before any file is written if the
address is not listed or has too little XIAN.

If the command stops at any point, run it again with the same folder. It keeps the
saved keys and never pays twice. Exit code 3 means that no block confirmed it yet, and 4 that you
chose not to send. Never delete the folder before the command has said `completed`.

Afterwards `my-new-keys/active.json` and `my-new-keys/authority.json` approve payments
as [above](#hybrid-accounts):

```sh
xian-wallet approve proposal.json --active-backup my-new-keys/active.json --authority my-new-keys/authority.json --out approval.json
```

A program passes `--key-file`, `--password-file` and `--yes`.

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

## Lost answers

A command that prepares a transaction first checks what this wallet home has sent.
So repeating it after a lost answer never pays twice:

| Error code | Meaning | What to do |
| --- | --- | --- |
| `earlier_transaction_open` | a transaction of this account has no receipt yet | submit the same files again, or wait; after 10 minutes the command works again |
| `earlier_transaction_completed` | the same call went through and nobody has seen it | read it with `receipt TX_HASH`, then decide whether you want to do it again |
| `earlier_payment_completed` | an x402 payment for this resource went through, but the resource never arrived | submit its files again, or pay once more with `x402 approve --again` |

The same call means the same contract, function and arguments. A new price, route
or deadline does not make a swap another one, and one staking step stands for all.
A different payment only waits while the outcome of the earlier one is open. Once
an answer has arrived, the same payment can be made again at once, and several
proposals can lie ready next to each other. The check knows only its own wallet
home, so prepare and submit with the same one.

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

A vote that pays or cancels a treasury payout (`dao.pay`, `dao.cancel_payout`)
carries only the number of the payout. Each review therefore reads the amount,
the token and the full recipient from your node, in the terminal, the inbox and
Telegram. If that fails, the review says so. A person has to decide each time:
no grant covers these calls, and `approve --yes` refuses them with
`person_required`.

The owner can sign a competing proposal with `approve --replaces OLD_HASH`
after resolving the old receipt. Both signed transactions can be relayed,
and only one can consume the nonce. Keep that operation owner-controlled.

## DEX and NFTs

`dex quote TOKEN_IN TOKEN_OUT AMOUNT --from ACCOUNT` finds the route over at most
three pools that brings the most. Use `dex allowance TOKEN_IN AMOUNT --from ACCOUNT
--out allowance.json` to review the amount the router can spend. An amount of zero
revokes that on-chain allowance. After the allowance finalizes, use
`dex prepare TOKEN_IN TOKEN_OUT AMOUNT --from ACCOUNT --to RECIPIENT
--slippage-bps BPS --out swap.json`. Its preview includes the exact amount,
minimum output, recipient, route and deadline. A proposal names pools only by
number, so each review reads from your node which token comes out, and warns if it
can't.

Some tokens take a fee of their own on every transfer. `fee_tokens` lists those of
the swap. No route passes through one, because the router refuses that. With the
allowance and the balance in place, the node tries the swap and the quote already
includes these fees, so `--slippage-bps` only has to cover the price. Until then,
`includes_token_fees` is `false`, and less arrives than the quote says.

Use `nft inspect COLLECTION TOKEN_ID` to read ownership and metadata.
`nft transfer COLLECTION TOKEN_ID --from ACCOUNT --to RECIPIENT --out
nft.json` uses the same approval flow as a fungible transfer.

## Staking

Stake XIAN with a validator, one of the computers that run the network, and get
a part of the fees people pay. Nobody can promise an amount, and a penalty for
the validator takes the same part of your stake.

`staking validators` lists them, first those that earn and keep the least.
Names are written by the validators themselves, so compare the address.
`staking show ACCOUNT` shows your stake at what it is worth now, the rewards to
collect, what is on its way out and what you received so far. `unknown` there
means that the node keeps no history. With `--json`, it is `null`.

```sh
xian-wallet staking stake VALIDATOR 100 --from primary --out step1.json
xian-wallet approve step1.json --account primary --out step1.approval.json
xian-wallet submit step1.json --approval step1.approval.json
xian-wallet staking stake VALIDATOR 100 --from primary --out step2.json
```

The first proposal lets the staking contract take exactly this amount. After its
completed receipt, the same command prepares the stake itself. `operation` in the
result says which one it is: `allow` or `stake`. To cancel an unused permission,
use `dex allowance currency 0 --spender validators --from primary --out cancel.json`.

`staking collect VALIDATOR` moves the rewards to your balance. Staking more or
taking out pays them as well. `staking take-out VALIDATOR 50` takes out a part,
and without an amount everything. The date is in `staking show` with a number:
once it is free, `staking fetch NUMBER` moves it to your balance.

The wallet keeps 20 XIAN free for each validator you have stake with, to pay the
fees of taking it out, and says how much you can stake at most. The review warns
if a step costs more than it brings, or if the validator would fall below the
stake it needs. The stake of your own validator is managed with the validator's
tools.

If an answer is lost, see [Lost answers](#lost-answers). After a completed step, look at
`staking show` before you prepare the next one.

In `xian-wallet ui`, open **Staking**, select an account and choose a step. The
terminal then asks for the amount and the proposal file. The **Accounts** tab
says when stake you took out is free.

## Names

A registered name stands for an account. Write it with `@` wherever a command takes
an address: `prepare --from primary --to @alice --amount 5 --out plan.json`. The
wallet asks your node for the account, says which one it is and puts its full
address into the proposal. A later change of the name does not change the
proposal. Without `@`, a word means one of your contacts, so a mistyped contact
never pays a stranger who has registered that word. Reviews also show the name that
the recipient has chosen for itself, read from the node of whoever approves.

```sh
xian-wallet names find alice --from primary      # free or taken, price and period
xian-wallet names register alice --from primary --out step1.json
xian-wallet names show primary                   # your names and how long you have them
xian-wallet names use alice --from primary --out use.json
xian-wallet names renew alice --from primary --out renew1.json
```

Registering and renewing take two proposals: an allowance for exactly the price,
then the same command again with a new `--out` file. `operation` says which one it
is: `allow`, `register` or `renew`. If the price rises in between, nothing is taken,
and the command prepares a new allowance. `names use` chooses the name that others
see for your account.

A new period starts with the block after it. Until then, `expires` is `null` and
changes are refused with `name_starts_soon`. A node without a complete index can't
list all names. `complete` is then `false`, and `names find NAME --from ACCOUNT`
adds a name of yours to the list. Pictures are set in the browser and mobile wallets.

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

Use `x402 quote URL --from ACCOUNT --to PAYEE --asset currency
--max-amount AMOUNT --settlement CONTRACT --out offer.json` to fetch an
exact HTTP 402 challenge. The command matches the payee, chain, asset,
amount ceiling, settlement contract and exact HTTPS or loopback resource.
For a custom XSC-002 token, replace `--asset currency` with its deployed
contract name, such as `--asset con_shop`. Quote the maximum in that token's
units. The settlement contract must support the selected token.
Approve with `x402 approve offer.json --active-backup FILE --out payment.json`.
Use the registered payer's encrypted active backup. Approval checks token
support and reads the current account epoch and that token's permit nonce
from the node.
The agent runs `x402 submit offer.json payment.json --out response.data`.
If the answer is lost, the payment may still have gone through and the error is
`payment_unconfirmed`. Submit the same approval file again: it cannot pay twice.
Until the resource has arrived, `x402 approve` refuses another payment for it.
This flow uses GET resources and the SDK's Xian x402 v2 exact profile.

## Private XIAN

On a network that enables `xian-matrict-n50-v1`, native XIAN can enter
the `con_native_shielded_pool` escrow. A private wallet has its own encrypted
backup. The public fee-paying account signs each outer transaction. Its address
and network connection are visible. Deposits disclose their amount and
withdrawals disclose their amount and public destination.

Build the pinned engine as the [README](../README.md#private-xian) shows and
keep its `xian-matrict-wallet` executable on PATH. The executable loads the packaged
WASM prover locally. Select a profile pinned to your own verifying node.
The public allowance requires transaction simulation. Operators can enable
`simulation_enabled` on a private RPC endpoint. Native pool records use
a locally chosen fee ceiling and stay on the owner’s device until submission.
Both preparation and signing require this node to report its committed
paid-metered fee policy. Choose at most the chain’s current per-transaction
chi limit. The wallet bounds its public allowance estimate by the same policy.
You can inspect a previously prepared proposal offline with `preview`.
The backend scans the full committed note and serial lists, with bounded
pages and checks against block headers. The full node supplies application
state. Saving a first-block hash alone does not authenticate arbitrary RPC
answers. Proof generation and decryption use the owner's machine.

In the dashboard (`xian-wallet ui`), open **Private XIAN** and choose an
action. The wallet continues in your terminal, prompts for local files and
hides passwords. You can also use the commands below. Amounts in `send` and
`private` are decimal XIAN with up to eight fractional digits.

```sh
xian-wallet private create --out private.wallet
xian-wallet account backup --private-wallet private.wallet --out recovery.wallet
xian-wallet private deposit private.wallet --from primary --amount 1 --out step1.json
```

If the pool allowance differs from one XIAN, the first proposal sets it to
exactly one XIAN. Review, approve and submit it. Wait for a completed
receipt, then repeat `private deposit` with `--out step2.json` to prepare
the deposit. When the allowance already matches, the first proposal is the
deposit. Check the reported operation before signing. Both transactions charge
the public account. To cancel an unused allowance, prepare `private revoke
--from primary --out revoke.json`, approve, submit and confirm its receipt.
Every step shows its fee limit in XIAN. Your node estimates it for the
allowance. The wallet uses 5,600 chi for the deposit and 44,000 for a payment
or withdrawal. Set another one with `--chi-limit`. The wallet checks the public balance before it builds a record.

A payment always spends two private pieces. A balance that is one single piece
needs `private prepare-spending WALLET --from primary --out prepare.json`
first. It adds an empty second piece and costs only the network fee.
`private status` shows when this is needed and how much one payment can move.

```sh
# Recipient
xian-wallet receive --private-wallet private.wallet --out receive.xmi

# Payer
xian-wallet send --private-wallet payer.wallet --from primary \
  --to receive.xmi --amount 0.00000010 --review-only
xian-wallet send --private-wallet payer.wallet --from primary \
  --to receive.xmi --amount 0.00000010 --out payment.json
xian-wallet preview payment.json
```

Share the single-use invoice file privately with the payer. The human receive
screen and payer's local review show its full SHA-256 fingerprint. A payer
can pass an independently obtained digest with `--invoice-fingerprint`.
Use `--review-only` for a local preview without a record. Confirming record
creation (or explicitly supplying `--authorize-record` in a trusted headless
process) authorizes the inner movement. Anyone holding that file can submit
a payment or withdrawal with a different fee payer. For deposits, someone
else can fund the same outputs before you. Keep the 0600 proposal on the
owner's machine even before the fee payer signs. `--yes` alone cannot
authorize record creation. Use `approve --expected-proposal-id ID` to match
the exact owner-reviewed file. Outer proposal expiry and fee limits apply to
that payer’s authorization. A copied inner record keeps its authority after expiry.
CLI previews and local inbox summaries omit
the bearer bytes.
The public pay record conceals the private amount and recipient. The signer
can inspect the public payer, pool ID, record digest, fee limit and expiry.
A network observer sees the fee payer, fee and pool call. A spend requires
two owned inputs and 50 candidate pairs. Usage patterns determine practical
anonymity.

```sh
xian-wallet account restore-backup recovery.wallet --private-out restored.wallet
xian-wallet balance --private-wallet restored.wallet
xian-wallet private status restored.wallet --from primary
xian-wallet private withdraw restored.wallet --from primary --amount 0.00000010 \
  --out withdrawal.json
```

Without `--to PUBLIC_ADDRESS` the withdrawal goes to the account of the fee
payer.

Keep the encrypted wallet and password separately. A restored wallet scans
committed history for payments received after its backup. Passwords are
prompted locally. For trusted headless use, `--password-file` accepts a
mode-0600 file. Wallet creation, backup and receipt produce no transaction.
Signing creates an approval. Submission can remain pending until a committed
receipt. Use `activity --private --refresh` or `receipt HASH` to reconcile
an uncertain submission. Status shows the current balance of the unlocked
wallet and locally tracked public transactions for the selected network.

Scripts can continue using `shielded create|invoice|restore|balance|sync`,
`shielded allowance` and `shielded prepare deposit|transfer|withdraw`.
Their amounts are integer atoms (100,000,000 atoms per XIAN). Any headless
process that creates a native record needs `--authorize-record`. Earlier scripts that used only `--yes`
must acknowledge that boundary. JSON preview and inbox responses now omit
the relayable record bytes. The local proposal file remains the input to
local approval and submission.
