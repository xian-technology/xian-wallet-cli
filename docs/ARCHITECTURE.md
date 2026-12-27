# Wallet CLI architecture

`domain.py` models the original transfer proposal and the typed contract
proposal. Both commit to a network identity, nonce, chi limit, exact payload,
and expiry. The signer produces a domain-bound approval and the exact SDK
transaction signature. Signing and submission verify that identity and the
transaction hash. The original v1 native transfer messages retain their
wire shape.

Registered hybrid accounts use a second approval version. The active keys sign
the proposal ID in a dedicated SDK domain and the transaction payload in its
protocol domain. Both signatures use Ed25519 and ML-DSA-65. An authority
file binds the committed record to a network fingerprint and sender for offline
review. Submission fetches the policy and record from the configured verifying
node. A local registry record blocks classical fallback and observed epoch or
policy rollback for that sender. Registration, rotation and recovery publish the
next encrypted master and reopen both backups before signing. Their signed
transitions can be relayed and retried by hash without sharing custody.
Both rotation and recovery require a signature from the committed recovery
role. Offline signing and online relay each check that authority.

`state.py` owns the local SQLite transaction boundary. Public account
metadata, contacts, profiles and watched assets are separate from custody.
`vault.py` encrypts account secrets with Argon2id and XChaCha20-Poly1305.
Authenticated data binds each secret to its public account, derivation
index, and backup version. Plaintext recovery stays in owner-only files or
in memory for the active operation. A watch-only account has no secret.

`activity.py` records transaction hashes, receipts and signing reservations.
The signer serializes signing by network, address and nonce. Revocable
grant counters and the exact signing reservation commit in one database
transaction. The journal captures the transaction hash before broadcast so
it remains available on restart. SDK committed receipts override pending
attempts. An explicit owner replacement names the previous transaction
hash and competes for the same nonce.

`proposals.py` makes every public proposal. It asks the journal whether the same
call may have happened already before it reads the nonce and simulates.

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
