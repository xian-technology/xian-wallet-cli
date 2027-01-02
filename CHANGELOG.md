# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-wallet-cli/releases).

## Unreleased

### Added

- Preview and submit private payments or withdrawals with the fee paid from private notes on opted-in test networks. Use `--single-proof` for the separately enabled transfer mode.
- Encrypt one-time invoices and hand authorized private payments to a separately approving fee sponsor. Set the default payment and withdrawal budget to 43,800 chi.

### Breaking

- Private wallet commands require a pinned engine bundle. Run the installer and set `XIAN_MATRICT_ENGINE` and `XIAN_MATRICT_ENGINE_SHA256`. For unattended private spends, pass the owner-approved preview ID with `--review-id`.
- Require pool state proofs for private sync. Recheck cached public pages in the wallet database and fetch only appended ranges.

## 0.9.0 - 2027-01-01

### Added

- **A name can be yours forever.** `names register --forever` and `names renew --forever` buy a name
  without an end for a single price, where the network offers it. `names find` shows both
  prices, and `names show` which names are yours forever.
- `xian-wallet apps` lists Xian Names (`names.xian.technology`).

### Changed

- The terminal wallet uses Python SDK 0.10 and runtime types 0.2 for public
  fee estimates and exact amounts.

### Fixed

- The Approvals tab keeps your selected request when the inbox refreshes.
  Pressing Enter after an automatic refresh now opens that request even if
  another proposal arrived first in the list.
- Public transfers, staking and name purchases use the network's fee mode,
  rate and transaction limit. Max can send the whole XIAN balance on a free
  network and leaves the full fee budget on a paid one. Fresh proposals
  show both the execution estimate and the amount reserved.
- WalletConnect checks a site's expected sender before preparing or sending
  a call. Expired requests and sessions that end during terminal review can
  no longer return a signature or submit a transaction. Pairing asks you to
  rerun setup when the installed transport files are out of date.
- Transfers and swaps stop if the network changes between looking up a name, balance or quote
  and preparing the proposal. This includes networks with the same chain ID and a different first block.
- `--amount max` can send XIAN when more than half the balance is needed for the fee.

## 0.8.0 - 2026-12-30

### Added

- `xian-wallet apps` lists the apps for Xian on the network in use with their web addresses,
  the same list as in the browser and mobile wallets. All eight apps have an address on
  `xian-mainnet-1`; the list is empty on other networks.

## 0.7.1 - 2026-12-28

### Changed

- **You can share your address without a network.** `account create`, `account restore`,
  `account list`, `receive` and the full-screen wallet show the new address of an account at
  once, also if the wallet has never reached the network. A note says so until the network has
  confirmed it. XIAN that somebody sends there is yours as soon as you are online.
- `account search` gives an account of an earlier version its new address without a network.

## 0.7.0 - 2026-12-28

### Added

- `account create` makes an account that is free and works at once on every network,
  also on those with strict accounts. The first payment needs no preparation. The
  recovery phrase gives the same address in the browser and mobile wallets.
- `account restore` and `account search` find older addresses and used accounts of a
  recovery phrase.
- `account upgrade` moves an old address to new keys on a network that lists it. It
  accepts an account of the wallet, an old private key or a recovery phrase and can be
  stopped and repeated at any point.
- New keys can live in the vault: `account upgrade NAME` puts them there, and
  `account add-keys` takes them from a file, also from the one that the browser or mobile
  wallet saved. The inbox, Telegram, grants, WalletConnect
  and x402 then work with these accounts on strict networks.
- `network add --strict-accounts` records that a network requires new accounts.
- `private prepare-spending` adds the second piece that a private payment needs,
  and `private status` says when it is needed.
- `staking` lists the validators, shows your stake and rewards, and prepares
  staking, collecting, taking out and moving the money to your balance once it is
  free. The full-screen wallet has the same steps under **Staking**.
- `account restore-backup` opens the encrypted backup file of the browser and mobile
  wallets with all accounts, also those with changed keys. `account backup --all` writes
  the same file.
- `send --amount max` sends all of a token, and of XIAN all that the fee leaves.
- `--to @alice` pays the account with that registered name. The proposal holds its full
  address, and reviews show the name the recipient has chosen for itself.
- `names` finds, lists, registers and renews names and chooses the one an account is
  shown with.
- `balance ACCOUNT --in EUR` and `ui --in EUR` show what the XIAN is worth in one of 14
  currencies, as the browser and mobile wallets do. `network dollar-token NAME CONTRACT`
  or `network add --dollar-token` says which token of the network is worth one US dollar.
- `portfolio` also finds tokens on the address that were never added, on a node that
  keeps a history.
- `account rename` and `account remove`. An account with a key is only removed after
  its backup file has been tested, or with `--without-backup` and its full address.
- `dex` swaps over up to three pools and with tokens that take a fee of their own. It
  chooses the route that brings the most, and reviews show the route and the token
  that comes out. `dex quote` returns `path` and `route` instead of `pair`.

### Changed

- Commands show the address that an account has on the selected network. It is `null`
  with a `note` while the network was never reached, or if nobody could use an address
  there. `account list` asks the network as well.
- Every command that prepares a transaction refuses to repeat one whose answer was
  lost: `earlier_transaction_open` while the outcome is unknown, at most for ten
  minutes, and `earlier_transaction_completed` until its receipt has been read.
  Scripts have to handle both codes, see [Lost answers](docs/WALLET.md#lost-answers).
- `x402 approve` refuses to pay for a resource again when an earlier payment went
  through but the resource never arrived (`earlier_payment_completed`). Use
  `--again` to pay once more on purpose.
- Approving a treasury payout shows the amount, the token and the full recipient,
  or says that they could not be read. `approve --yes` refuses such a call with
  `person_required`.
- The optional WalletConnect transport uses version 2.26.2 under the
  WalletConnect Community License. It sends no usage statistics.
- Private payments need no `--chi-limit`: each step uses its usual limit and
  shows it in XIAN. The wallet checks the public balance before it builds a
  payment.
- `private withdraw` without `--to` goes to the account that pays the fee.
- Errors of private payments say what is wrong and what to do.

### Fixed

- The dashboard no longer ends with an error if it refreshes while it starts or closes.
- An approved x402 payment that was never submitted no longer blocks later x402
  payments with that token. A new one can be approved once it has expired.
- `x402 submit` says that a payment may have gone through when the answer is lost
  or too large. It said only that the resource could not be read, so a new
  payment could be approved for something already paid.
- A node that stops answering after a transaction was sent leaves it `pending`
  with its hash. Some failures ended in an error without the hash, which looked
  as if nothing had been sent.
- Sites learn whether a call was submitted. The bridge reported an error
  although the transfer was sent.
- Requests no longer get lost behind slow storage.
