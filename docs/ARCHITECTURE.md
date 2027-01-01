# Wallet CLI architecture

`domain.py` models the original transfer proposal and the typed contract
proposal. Both commit to a network identity, nonce, chi limit, exact payload,
and expiry. The signer produces a domain-bound approval and the exact SDK
transaction signature. Signing and submission verify that identity and the
transaction hash. The original v1 native transfer messages retain their
wire shape.

Accounts of strict networks use two more approval versions. Their active keys sign the
proposal ID in the role `wallet_approval` and the transaction payload in its protocol
domain, both with Ed25519 and ML-DSA-65. The version for the first transactions carries
the public record, which must hash to the sender's address and equal the one of the
network if that has any. The transaction signature then has the role `opening`, so neither
version can pass for the other. Submission reads policy and record from the configured
verifying node. The signer remembers the last ones it saw and refuses to go back.
Key changes publish the next encrypted master and reopen both backups before signing.
They need a signature of the committed recovery role and can be retried by hash.

`addresses.py` decides which address of an account is shown. It keeps what it learned per
chain ID: whether it is strict, which never turns back, which old addresses work, and what
was shown. Signing does not depend on it: an account signs for the sender of the proposal
with whatever keys it has for that address.

`state.py` owns the local SQLite transaction boundary. Public account
metadata, contacts, profiles and watched assets are separate from custody.
`vault.py` encrypts account secrets with Argon2id and XChaCha20-Poly1305.
Authenticated data binds each secret to its public account, derivation
index, and backup version. Plaintext recovery stays in owner-only files or
in memory for the active operation. A watch-only account has no secret.

`wallet_file.py` reads and writes the backup file that all Xian wallets share. The format
belongs to the browser wallet; `tests/fixtures/wallet-files` holds files that the browser and
mobile code wrote. `wallet_import.py` plans everything a file changes and then writes it in one
transaction, so a damaged file changes nothing. What the other wallet knew about a network
counts only where it is stricter. Changed keys of an account that is already here need the
confirmation of the node. `wallet_export.py` collects the accounts for a new file.

`activity.py` records transaction hashes, receipts and signing reservations.
The signer serializes signing by network, address and nonce. Revocable
grant counters and the exact signing reservation commit in one database
transaction. The journal captures the transaction hash before broadcast so
it remains available on restart. SDK committed receipts override pending
attempts. An explicit owner replacement names the previous transaction
hash and competes for the same nonce.

`proposals.py` makes every public proposal. It asks the journal whether the same
call may have happened already before it reads the nonce and simulates.
The SDK verifies public fee data in a completed simulation or reads a
same-height policy and rate. The fresh proposal carries those terms in
a private display attribute. They never enter proposal files, hashes,
approval messages or signed transactions. `Maximum.check` checks the final
budget with the real nonce and amount before the CLI writes a proposal.

`review_facts.py` reads what a proposal can't prove from the approver's own node: the
payout behind a treasury vote, the token that a swap buys, the price of a name and
the name of a recipient. Nothing of it comes from the proposal file.
`registry.py` asks the name registry.
`routes.py` finds the best way over the pools of the DEX.

`agent_cli.py` exposes request and approval exchange over a Unix socket.
The owner configures authentication and authorizes the action through a
terminal inbox, the Telegram bridge or a preauthorized transfer grant.
The agent receives the signed artifact and owns submission and recovery.
The signer database and password live under the signer’s OS authority.
Revoking a grant prevents future signing and the chain enforces replay
protection on released signatures.

`chain.py` adapts the Xian SDK for simulation, identity, balance, event
reads and finality. Public HTTPS RPCs use an explicit saved identity.
`chain_apps.py`, `payments.py`, and `shielded.py` own reviewed product
operations. x402 keeps its independent permit nonce ledger. The native XIAN
pool uses the shared local JavaScript/WASM engine over stdin. `matrict_history.py`
reads immutable note and serial prefixes from a trusted validating node and
checks the sampled root against a committed header. The wallet serializes owner
updates through a sibling file lock and atomically publishes the encrypted
backup before exposing invoices or records. Native pool records become relayable
when created. The owner reviews intent
and chooses a local chi cap before authorizing that step. Native generation,
inspection and signing run locally. RPC simulation and remote signer brokers
reject pool records. Status and agent reviews contain only derived fields.
Native proposals have their own version and bind the genesis pool ID in the approval.
`staking.py` holds the staking rules as plain functions: what the contract says,
how much is possible and how a step is explained. They follow the JavaScript SDK,
so all wallets show the same amounts. `staking_cli.py` turns a step into a contract
proposal for the commands and the Textual wallet.
The optional WalletConnect sidecar validates session scope and invokes
the same CLI review and signer for each write.

Rich previews, the Textual wallet and the remote review format use
the same proposal structure. The UI borrows the browser wallet's dark
surfaces and green accent. Accounts expose receiving addresses and a QR,
activity preserves status by transaction hash, and each approval presents
the exact call and limits before signing.
