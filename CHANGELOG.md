# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-wallet-cli/releases).

## Unreleased

### Changed

- The optional WalletConnect transport uses version 2.26.2 under the
  WalletConnect Community License. It sends no usage statistics.

### Fixed

- Sites learn whether a call was submitted. The bridge reported an error
  although the transfer was sent.
- Requests no longer get lost behind slow storage.
