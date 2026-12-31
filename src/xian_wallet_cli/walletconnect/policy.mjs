export const supported = new Set([
  "xian_requestAccounts", "xian_accounts", "xian_chainId", "xian_getWalletInfo",
  "xian_signMessage", "xian_prepareTransaction", "xian_signTransaction",
  "xian_sendTransaction", "xian_sendCall",
]);

const supportedEvents = new Set(["accountsChanged", "chainChanged", "connect", "disconnect"]);

const scopeChains = (key, scope) => key.includes(":") ? [key] : scope.chains ?? [];

// SignClient.connect() sends a dapp's required namespaces as optional ones. Read a
// proposal without required scope from those, less what this wallet cannot serve.
function requestedNamespaces({ requiredNamespaces, optionalNamespaces }, chain) {
  if (Object.keys(requiredNamespaces ?? {}).length) return requiredNamespaces;
  return Object.fromEntries(Object.entries(optionalNamespaces ?? {})
    .filter(([key, scope]) => key.split(":")[0] === "xian" && scopeChains(key, scope).includes(chain))
    .map(([key, scope]) => [key, {
      chains: [chain],
      methods: (scope.methods ?? []).filter((method) => supported.has(method)),
      events: (scope.events ?? []).filter((event) => supportedEvents.has(event)),
    }]));
}

export function reviewedNamespaces(proposal, chain, account) {
  const events = new Set();
  const methods = new Set();
  const requested = Object.entries(requestedNamespaces(proposal, chain));
  if (!requested.length) throw new Error("The dapp must request an explicit Xian scope.");
  for (const [key, scope] of requested) {
    const chains = scopeChains(key, scope);
    if (key.split(":")[0] !== "xian" || !chains.length || chains.some((id) => id !== chain)) {
      throw new Error("The dapp requested an unsupported network.");
    }
    for (const event of scope.events ?? []) {
      if (!supportedEvents.has(event)) throw new Error("The dapp requested an unsupported event.");
      events.add(event);
    }
    for (const method of scope.methods ?? []) {
      if (!supported.has(method)) throw new Error("The dapp requested an unsupported method.");
      methods.add(method);
    }
  }
  if (!methods.size) throw new Error("The dapp must request an explicit wallet method.");
  return { xian: { accounts: [`${chain}:${account}`], chains: [chain], methods: [...methods], events: [...events] } };
}

const current = (expiry) => expiry === undefined || (Number.isFinite(expiry) && expiry > Date.now() / 1000);

function matchesSender({ method, params }, account) {
  if (method !== "xian_sendCall" && method !== "xian_prepareTransaction") return true;
  const fields = Array.isArray(params) ? params[0] : params;
  const expected = fields?.intent?.expectedSender;
  return expected === undefined || expected === account;
}

export function permits(session, chain, account, requestChain, request) {
  const { method, expiryTimestamp } = request;
  if (!current(session?.expiry) || !current(expiryTimestamp) || !matchesSender(request, account)) return false;
  return requestChain === chain && inScope(session?.namespaces?.xian, method, `${chain}:${account}`);
}

function inScope(scope, method, account) {
  return supported.has(method) && Boolean(scope?.methods.includes(method) && scope.accounts.includes(account));
}

// Site text for one terminal line, without characters that steer or reorder it.
export const shown = (text) => JSON.stringify(text ?? "").slice(0, 300)
  .replace(/[^\x20-\x7e]/g, (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`);

// The wallet's own word for the outcome, as the provider contract of Xian sites states it.
export function submission({ tx_hash: txHash, status, message }) {
  const finalized = status === "completed" || status === "failed";
  return {
    txHash,
    submitted: true,
    admission: status === "rejected" ? "rejected" : "accepted",
    finalized,
    message,
    receipt: finalized ? { success: status === "completed", txHash, message } : null,
  };
}
