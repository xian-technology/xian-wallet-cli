import assert from "node:assert/strict";
import test from "node:test";
import { permits, reviewedNamespaces, shown, submission } from "../src/xian_wallet_cli/walletconnect/policy.mjs";

const chain = "xian:local-test";
const account = "a".repeat(64);

test("only reviewed chains and methods are permitted", () => {
  const namespaces = reviewedNamespaces(
    { requiredNamespaces: { xian: { chains: [chain], methods: ["xian_sendCall"], events: ["disconnect"] } } },
    chain, account,
  );
  assert.equal(permits({ namespaces }, chain, account, chain, "xian_sendCall"), true);
  assert.equal(permits({ namespaces }, chain, account, chain, "xian_signMessage"), false);
  assert.equal(permits({ namespaces }, chain, account, "xian:other", "xian_sendCall"), false);
  assert.equal(permits({ namespaces, expiry: 1 }, chain, account, chain, "xian_sendCall"), false);
  assert.equal(permits({ namespaces }, chain, "b".repeat(64), chain, "xian_sendCall"), false);
  assert.throws(() => reviewedNamespaces({ requiredNamespaces: { xian: { chains: [chain], methods: ["unknown"] } } }, chain, account));
  assert.throws(() => reviewedNamespaces({ requiredNamespaces: { eip155: { chains: ["eip155:1"], methods: ["eth_sendTransaction"] } } }, chain, account));
});

test("a scope the WalletConnect SDK moved to optional is reviewed", () => {
  // SignClient.connect() sends every required namespace as an optional one.
  const proposal = {
    requiredNamespaces: {},
    optionalNamespaces: {
      eip155: { chains: ["eip155:1"], methods: ["eth_sendTransaction"], events: ["message"] },
      xian: { chains: ["xian:other", chain], methods: ["xian_sendCall", "unknown"], events: ["disconnect", "unknown"] },
      [chain]: { methods: ["xian_signMessage"] },
    },
  };
  assert.deepEqual(reviewedNamespaces(proposal, chain, account), {
    xian: {
      accounts: [`${chain}:${account}`], chains: [chain],
      methods: ["xian_sendCall", "xian_signMessage"], events: ["disconnect"],
    },
  });
  for (const optionalNamespaces of [undefined, { eip155: { chains: [chain], methods: ["xian_sendCall"] } },
    { xian: { chains: ["xian:other"], methods: ["xian_sendCall"] } }, { xian: { chains: [chain], methods: ["unknown"] } }]) {
    assert.throws(() => reviewedNamespaces({ optionalNamespaces }, chain, account), /explicit/);
  }
});

test("a site's address cannot steer the terminal", () => {
  assert.equal(shown("https://a.example\u009b2J\u202e\x1b[2J\n"), '"https://a.example\\u009b2J\\u202e\\u001b[2J\\n"');
  assert.equal(shown(undefined), '""');
  assert.equal(shown("a".repeat(400)).length, 300);
});

test("a site learns whether the network took the call and how it ended", () => {
  const outcome = (status, message) => {
    const { submitted, admission, finalized, receipt } = submission({ tx_hash: "AB", status, message });
    return [submitted, admission, finalized, receipt?.success];
  };
  assert.deepEqual(outcome("pending"), [true, "accepted", false, undefined]);
  assert.deepEqual(outcome("completed"), [true, "accepted", true, true]);
  assert.deepEqual(outcome("failed", "too low"), [true, "accepted", true, false]);
  assert.deepEqual(outcome("rejected", "bad nonce"), [true, "rejected", false, undefined]);
  assert.equal(submission({ tx_hash: "AB", status: "failed", message: "too low" }).receipt.message, "too low");
  assert.equal(submission({ tx_hash: "AB", status: "rejected", message: "bad nonce" }).message, "bad nonce");
});
