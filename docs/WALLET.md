# Wallet workflows

## Addresses

`account create NAME` makes an account with a new recovery phrase. It costs nothing, needs
no registration and has its address at once. The first payment works like every other.

A recovery phrase has two addresses. Older networks use one, and strict networks, which
require new accounts, the other. The wallet asks the selected node which kind it is and
shows the address that works there:

- **A network the wallet never reached:** no address yet. It appears after the first
  contact and stays available without a connection.
- **A strict network:** the new address. If the network took over the old address with its
  XIAN, the old one comes first until you change that yourself, and `other_address` is the
  new one. Both work: use the full address after `--from`.
- **An imported key that a strict network does not know:** no address, because nobody
  could move XIAN sent to it. Create a new account.

`account restore` also looks for older addresses and for used accounts of the phrase and
adds them under names such as `primary-1`. If the network could not be reached,
run `account search NAME` later. It is also needed once for accounts that an earlier version
of this wallet made.

Once a network was strict, it stays strict for this wallet. If a node says otherwise,
your address stays and the wallet warns you: use another node before you send. If you know
from a trusted source that a network is strict, say so with `network add … --strict-accounts`,
so that not even the first answer has to be believed.

A watched address that the network has not seen can be a new account or an old address
that nobody can use there. The wallet says so, because it can't tell.

## Approve on an offline machine

An account of a recovery phrase can approve without any connection: its first transactions
carry its public keys. A machine that is never connected can't ask what the network
requires, so tell it once, before you create the account. Then it shows the address:

```sh
xian-wallet network add main https://node.example --chain-id "$CHAIN_ID" --first-block-hash "$HASH" --strict-accounts
xian-wallet network use main
xian-wallet account create primary
```

The connected machine only watches the address, prepares and submits:

```sh
xian-wallet account watch primary "$ADDRESS"
xian-wallet prepare --from "$ADDRESS" --to "$RECIPIENT" --amount 1 --out proposal.json
xian-wallet approve proposal.json --account primary --out approval.json
xian-wallet submit proposal.json --approval approval.json
```

Only `approve` runs on the offline machine, where `primary` is the account with the keys.

An approval has two signatures. One covers the whole proposal with its network, expiry
and highest cost, in the role `wallet_approval`, so it never counts as a transaction. The
other one covers the exact transaction. The approval of a first transaction also has the
public keys, and they must belong to the sender's address. `submit` checks
both signatures against the keys that your node has. Each wallet remembers the latest keys
and the strictest policy it has seen for a sender and refuses to go back.

The keys can also stay in an encrypted file outside the vault. Then bring the public
keys from a connected machine through a channel you trust:

```sh
xian-wallet account export-authority "$ADDRESS" --out authority.json
xian-wallet approve proposal.json --active-backup active.json --authority authority.json --out approval.json
```

Permits and x402 payments are signed with the same keys. A contract can check them only
after the first transaction of the account. New accounts can't sign messages.

## Change the keys of an account

If somebody may have seen your keys, replace them. The address stays the same. Afterwards
the recovery phrase alone no longer opens the account on this network: you need the new
files.

Export the current public keys, and get the next nonce of the account from your node. Then
authorize the change, offline if you like:

```sh
xian-wallet account export-authority primary --out authority.json
xian-wallet account change-keys rotate --account primary --authority authority.json --nonce "$NEXT_NONCE" --out rotated
xian-wallet account submit-transition rotated/transition.json --address "$ADDRESS"
xian-wallet account add-keys primary --active-backup rotated/active.json
```

`change-keys` writes `rotated/master.json` and `rotated/active.json`, encrypted, and opens
both again before it signs. The password needs at least 12 characters. Copy
`master.json` to a second place. It replaces the keys the next time, with
`--credential rotated/master.json` in place of `--account`. `add-keys` takes the new keys
into the vault as soon as the network has them, and `account backup` then includes them.
It also opens `master.json`, and the file that the browser or mobile wallet saved when it
changed the keys.

`change-keys recover` does the same if only the recovery keys are left. Keep the old files
until the network has the new keys. After a timeout, submit the same signed file again. To
get `active.json` back from the master:

```sh
xian-wallet account restore-active --master rotated/master.json --authority rotated-authority.json --out restored-active.json
```

## One backup file for all Xian wallets

The command line, browser and mobile wallets write and read the same encrypted file. An
account whose keys were changed does not come back from its recovery phrase alone, but it
does from this file.

```sh
xian-wallet account backup --all --out my-wallet.json
xian-wallet account restore-backup my-wallet.json
```

The wallet asks for the vault password and for the one of the file, which needs at least 12
characters. In headless mode, `--password-file` stands for both, unless
`--backup-password-file` names another one for the file.

| | Taken over from a file | Saved in a file |
| --- | --- | --- |
| Accounts of the recovery phrase, imported keys, names | yes | yes |
| Changed keys of accounts | yes | yes |
| Second recovery phrase | - | only the keys of its accounts; save the phrase itself with `account export-recovery` |
| Networks | if the first block is known here, otherwise the wallet shows the `network add` command | yes |
| Tokens | on networks that this wallet has | yes |
| Watched addresses, contacts, grants | - | no |
| Private XIAN | no | no, use `account backup --private-wallet` |

The wallet says what it leaves out.

Restoring adds to what is here. An account that is already in the vault stays as it is, and a
name that is taken gets a number behind it. Changed keys reach such an account only if the
network in use confirms them, so an old file never replaces newer keys. For a new account the
wallet tells you if it could not check them. A damaged file or a wrong password changes
nothing, and a file can make the wallet stricter about a network, but never less strict.

In the other direction it is different: the browser and mobile wallets replace their accounts
with those of the file, and the password of the file becomes the password of that wallet.

If your accounts have different vault passwords, `backup --all` names the ones that don't
open. Leave them out with `--without NAME` and save them on their own.

## Rename or remove an account

`account rename OLD NEW` changes the name on this device and asks for the vault
password, because the name is sealed together with the key. Grants of the account go
with it. Older backups keep working and restore the old name.

`account remove NAME --backup FILE` first tests the backup, then removes the account and
its grants. The file can be the one of this account or one from `backup --all`. It must
open the same address, and if the account has got new keys, it must have the current ones.
If the backup has another password than the vault, add `--backup-password-file`.
Without a tested backup the command stops with `backup_required`.
If you really want to lose the account, use `--without-backup ADDRESS` with its full
address. The record of what was sent stays on the device.

## Move an old address to new keys

A network that takes over balances of an earlier network lists the old addresses.
Each of them can register new keys once, with the old private key or recovery phrase,
until the validators close this. The address and its balance stay the same.

```sh
xian-wallet --network NETWORK account upgrade primary --out my-new-keys
```

With the name of an account, the wallet uses its key and password, and the account can
send right afterwards. Make a new `account backup` then: older ones don't have the new keys.
Without a name, the wallet asks for the old key or phrase and for a new password. For a phrase it tries
the addresses that the browser and mobile wallets and the Python SDK ever made from it.
If several of them are listed, choose one with `--address` and use a new folder for each.

The command writes the new keys to `my-new-keys/master.json`, encrypted, opens the file
again and only then asks whether to send. Copy the file to a second place first. The
upgrade costs what the network has set, and is refused before any file is written if the
address is not listed or has too little XIAN.

If the command stops at any point, run it again with the same folder. It keeps the
saved keys and never pays twice. Exit code 3 means that no block confirmed it yet, and 4 that you
chose not to send. Never delete the folder before the command has said `completed`.

After an upgrade without a name, take the new keys into the vault, or approve payments with
the files as [above](#approve-on-an-offline-machine):

```sh
xian-wallet account add-keys primary --active-backup my-new-keys/active.json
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

## Public fees and Max

When you prepare a public transaction, the wallet checks the simulated
chi use, fee mode, exchange rate and network cap. For older simulations or
estimates needed before a simulation it reads the committed policy and rate
at one block height. If the policy cannot be verified, prepare again when
the node is ready.

**Estimated fee** prices the simulated execution. **Fee reservation** covers
the full chi limit, including any margin. On a paid network the actual charge
depends on the chi used at execution and half of any unused chi, rounded down.
The saved proposal keeps the exact chi limit. An offline preview cannot
verify a current XIAN fee.

With `--amount max`, a free network allows the full XIAN balance, including
fractions below eight places. On a paid network the wallet leaves the
reservation and rounds the amount down to eight places. When it chooses the
budget it allows one more chi for the length of the final amount, within the
network cap. If the final amount needs a larger budget than the balance
covers or the policy changes, prepare Max again.

Both modes enforce the network's chi limit. Free mode also removes the
staking reserve for future withdrawals. Private XIAN still requires the
separate paid policy check and local private wallet workflow.

## Lost answers

A command that prepares a transaction first checks what this wallet home has sent.
So repeating it after a lost answer never pays twice:

| Error code | Meaning | What to do |
| --- | --- | --- |
| `earlier_transaction_open` | a transaction of this account has no receipt yet | submit the same files again, or wait; after 10 minutes the command works again |
| `earlier_transaction_completed` | the same call went through and nobody has seen it | read it with `receipt TX_HASH`, then decide whether you want to do it again |
| `nonce_already_signed` | an approved transaction was never sent, or never arrived, and the new proposal uses its nonce | submit the files of the first one, or approve the new one with `--replaces OLD_HASH`; only one of the two can go through |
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
xian-wallet names find alice --from primary      # free or taken, prices and period
xian-wallet names register alice --from primary --out step1.json
xian-wallet names show primary                   # your names and how long you have them
xian-wallet names use alice --from primary --out use.json
xian-wallet names renew alice --from primary --out renew1.json
```

`register` buys the name for one period, which `find` shows as `days`. With
`--forever` it never ends and costs `forever_price` once. `renew --forever` turns a
name you have for a period into one forever, for the full price: paid time is not
deducted. `forever_price` is `null` on a network that sells names for a period only.

Registering and renewing take two proposals: an allowance for exactly the price,
then the same command again with a new `--out` file. `operation` says which one it
is: `allow`, `register` or `renew`. If the price rises in between, nothing is taken,
and the command prepares a new allowance. `names use` chooses the name that others
see for your account.

A new period starts with the block after it. Until then, `expires` is `null` and
changes are refused with `name_starts_soon`. A name without an end has `"forever"`
there, starts at once and can't be renewed. A node without a complete index can't
list all names. `complete` is then `false`, and `names find NAME --from ACCOUNT`
adds a name of yours to the list. Pictures are set in the browser and mobile wallets.

## Apps

`xian-wallet apps` lists the apps for Xian on the selected network with their web addresses.
It is the list of the browser and mobile wallets, and it is part of the wallet: nothing is
loaded for it. With `--json` before `apps` you get the chain ID and the list. This wallet
opens no sites and keeps no connections to them.

The list lives in `xian-js` (`packages/client/src/apps.ts`). After a change there, run
`node scripts/sync-apps.mjs`; with `--check` it only says whether both are the same.

## Message signing and WalletConnect

`message sign MESSAGE_FILE --account ACCOUNT --out signature.json` displays
the UTF-8 message and signs the browser-compatible Xian chain/account
envelope. `message verify MESSAGE_FILE signature.json` verifies it locally.

Install the optional transport with `walletconnect setup` on Node.js 22 or
later, set `XIAN_WALLETCONNECT_PROJECT_ID` to your Reown project ID, and
run `walletconnect pair --account ACCOUNT --network PROFILE`. If a wallet
update changes the bridge or its dependencies, pairing asks you to run
`walletconnect setup` again. Pairing requests identify scope, chain and account. Terminal confirmation is
required to connect and to sign each write. The app pairs for one selected
chain and account. The scope includes account reads, message signing, and
preparing, signing or sending transactions and contract calls. A site's
`expectedSender` must match the paired account. The wallet checks the session
and request expiry again after terminal review, before it releases the
signature or submits the transaction. Ctrl+C disconnects the active sessions.

## x402 payments

Use `x402 quote URL --from ACCOUNT --to PAYEE --asset currency
--max-amount AMOUNT --settlement CONTRACT --out offer.json` to fetch an
exact HTTP 402 challenge. The command matches the payee, chain, asset,
amount ceiling, settlement contract and exact HTTPS or loopback resource.
For a custom XSC-002 token, replace `--asset currency` with its deployed
contract name, such as `--asset con_shop`. Quote the maximum in that token's
units. The settlement contract must support the selected token.
Approve with `x402 approve offer.json --account NAME --out payment.json`, or with
`--active-backup FILE` for keys outside the vault. The payer must have sent a transaction
before. Approval checks token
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

Build the pinned engine as the [README](../README.md#private-xian) shows.
Set `XIAN_MATRICT_ENGINE` to the absolute path of the owner-only bundle and
`XIAN_MATRICT_ENGINE_SHA256` to its separately approved installation digest.
The bundle includes the JavaScript dependencies and WASM prover. Rebuild and
review it after a Node upgrade. The CLI ignores `NODE_OPTIONS`, `NODE_PATH`,
`XIAN_MATRICT_WASM` and wallet executables on `PATH`. Select a profile pinned to your own verifying node.
The public allowance requires transaction simulation. Operators can enable
`simulation_enabled` on a private RPC endpoint. Native pool records use
a locally chosen fee ceiling and stay on the owner’s device until submission.
Both preparation and signing require this node to report its committed
paid-metered fee policy. Choose at most the chain’s current per-transaction
chi limit. The wallet bounds its public allowance estimate by the same policy.
You can inspect a previously prepared proposal offline with `preview`.
A movement preview with `--review-only` checks the pool and committed height
without downloading notes or serials. Creating the record still requires
the complete verified ledger.
The first scan checks the committed counts and every public row with V4
state proofs. Later commands recheck public pages in the owner-only wallet
database and request only missing ranges. The node sees public ranges and
checkpoint heights. Use a validating node you trust for the headers. A
missing or conflicting proof stops the scan. The cache contains no ownership
information and cannot replace an encrypted private backup.
Proof generation and decryption use the owner's machine.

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
allowance. The wallet uses 5,600 chi for the deposit and 43,800 for a payment
or withdrawal. Set another one with `--chi-limit`. The wallet checks the public balance before it builds a record.

A payment with a public fee payer spends two private pieces. A balance that is one single piece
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

### Pay the fee from private XIAN

Only a fresh experimental network built with `private_fees=True` and the matching local wallet engine supports this command. Use test funds. The existing public fee and optional sponsor workflows remain available.

Preview a private invoice payment on the owner's machine. The preview verifies the pool checkpoint and reads the encrypted wallet locally without requesting its password or signing. It requests the same capabilities and price in every mode. A remote node can still observe your connection and timing. Submission verifies the complete history.

```sh
xian-wallet private spend private.wallet --invoice bob.invoice --amount 200 --review-only
```

Check the chain, pool, invoice fingerprint, amount, fee and total. If the review shows exactly 180 XIAN in fees, the following command prompts for approval and submits once. Choose a new hash file each time.

```sh
xian-wallet private spend private.wallet --invoice bob.invoice --amount 200 --fee 180 --receipt payment.hash
```

For a withdrawal, replace `--invoice bob.invoice` with `--withdraw-to PUBLIC_ADDRESS`. The amount is the net payout. Review its own fee. A changed price stops submission. Interactive submission prompts for confirmation.

For unattended submission, have the owner review the preview from `xian-wallet --json private spend ... --review-only`. Retain its `data.review_id` locally. Pass `--authorize-and-submit --review-id APPROVED_ID` together with the exact `--fee` and a new `--receipt` path. JSON submission requires these options. The ID binds the chain and first block, pool, mode, exact invoice or withdrawal destination, amount, fee and encrypted wallet state. A changed wallet, including a sync that rewrites the backup, requires a fresh review. The ID checks consistency with a prior preview. It cannot authenticate the owner. Never automatically approve a freshly recomputed ID. Keep the password and approval process under owner control.

The original two-proof payment needs four spendable notes in two separate pairs and enough cover for two disjoint sets of 100 references. A withdrawal needs one pair and 100 references. A sufficient total balance alone may be unusable. This mode never falls back to a public payer.

For the experimental single-proof payment, the network must also enable `single_proof_fees=True` at genesis. Use a matching local SDK and test funds. Preview it explicitly.

```sh
xian-wallet private spend private.wallet --invoice bob.invoice --amount 200 --single-proof --review-only
```

Check the exact fee and keep `--single-proof` when submitting. For example, if you approve a quoted fee of 90 XIAN, replace `--review-only` with `--fee 90 --receipt payment.hash`. The two selected notes must cover 290 XIAN together. The recipient receives 200 XIAN. There is no automatic switch to a different fee mode. Withdrawals already use one proof and do not accept this option.

In both modes the fee and operation are public. No public payer address is supplied. The submission node may observe your network address. Single-proof payments have a recognizable format and need independent review before use with real funds.

The hash file is saved before broadcast. Admission alone does not mean the transaction is final. After an interruption check the saved hash and sync the private wallet before trying again. A submitted frame can still be relayed. Keep invoices, signed records and wallet files private.

### Encrypt an invoice and ask a sponsor to pay the fee

Use the `private` subcommands below on the experimental network with test
funds. An optional sponsor pays the public fee for a private payment.
The sponsor does not need your wallet, password, invoice, amount or public
account. A shared sponsor can reduce links to your usual account. Anyone
watching the chain still sees the fee payer, timing and candidate inputs.
The sponsor can link your handoff to the payment. Network and messaging
metadata may identify you.

The recipient runs these commands locally.

```sh
xian-wallet private exchange-key --out invoice.key
xian-wallet private receive recipient.wallet --invoice-key-file invoice.key --out invoice.enc
```

Give the payer the encrypted invoice. Transfer its fresh key over a separate,
authenticated private channel. Confirm the full SHA-256 fingerprint of the
**decrypted** invoice independently. Keep key files owner-only (0600).
For a self-funded payment, use `private send sender.wallet --from primary`
with `--invoice-key-file invoice.key --to invoice.enc` and the usual amount
and output options.

For a sponsored payment, agree on the sponsor's public address and use a
different fresh key. Replace uppercase placeholders with verified values.
The private owner runs these commands and reviews the amount, recipient,
pool and sponsor before authorizing the payment.

```sh
xian-wallet private exchange-key --out sponsor.key
xian-wallet private request-sponsor sender.wallet --amount 1.25 \
  --to invoice.enc --invoice-key-file invoice.key --invoice-fingerprint FINGERPRINT \
  --sponsor SPONSOR_ADDRESS --key-file sponsor.key --delay-seconds 120 --out request.enc
```

Share only `request.enc` with that sponsor. Transfer its key separately
and authenticate the printed request ID. Never reuse either key.
**Sharing the record authorizes the movement.** The sponsor wallet waits
for the requested delay (0 to 2,700 seconds), then accepts requests for
15 minutes. Anyone with the decrypted record can submit it immediately
or after expiry with another fee payer. The chain does not enforce this
window or the requested sponsor. Check committed balances and receipts
before creating another payment.

The sponsor uses a separate wallet and a funded public account.
The local verifier checks the record against authenticated history.
A successful check creates an unsigned proposal. A competing transaction
can still cause a fee on failure. Review the fee, record digest, network
and proposal ID before approving.

```sh
xian-wallet private sponsor request.enc --from primary --key-file sponsor.key \
  --request-id REQUEST_ID --max-chi 43800 --out pay.json
xian-wallet preview pay.json
xian-wallet approve pay.json --account primary --expected-proposal-id PROPOSAL_ID --out pay.approval.json
xian-wallet submit pay.json --approval pay.approval.json
```

The proposal expires within five minutes and at the latest when the
request expires. Check `receipt TX_HASH` before retrying. Keep the
proposal on the sponsor's machine. This flow accepts only private
payments. Deposits and withdrawals retain their public boundaries.

### Local proving on desktop

For a local SDK revision, set `XIAN_MATRICT_SDK_SOURCE` to the trusted
xian-js checkout before running `scripts/install-matrict-engine.sh`.
The installer checks out the pinned commit. WASM is the default.
To enable the optional POSIX helper, build `xian-matrict-prove` from
trusted xian-contracting sources and set `XIAN_MATRICT_NATIVE` to its
absolute path and `XIAN_MATRICT_NATIVE_SHA256` to the independently
verified lowercase SHA-256 of that build. The helper has access to
sensitive inputs. Never accept this configuration from a payment or
counterparty. The Node wallet checks the outputs and proof locally.
A configured failure stops the spend. Unset both variables to use WASM.
