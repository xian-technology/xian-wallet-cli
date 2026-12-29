// Copies the app list of xian-js, which lies beside this repository, into the package.
// With --check it only tells whether the copy is current.
import { readFileSync, writeFileSync } from "node:fs";

const { XIAN_APPS, XIAN_APP_ADDRESSES } = await import(new URL("../../xian-js/packages/client/src/apps.ts", import.meta.url));
const target = new URL("../src/xian_wallet_cli/apps.json", import.meta.url);
const apps = XIAN_APPS.map(({ id, name, about, forDevelopers = false }) => ({ id, name, about, for_developers: forDevelopers }));
const wanted = `${JSON.stringify({ apps, addresses: XIAN_APP_ADDRESSES }, null, 2)}\n`;

if (!process.argv.includes("--check")) {
  writeFileSync(target, wanted);
} else if (readFileSync(target, "utf8") !== wanted) {
  console.error("The app list is not the one of xian-js. Run: node scripts/sync-apps.mjs");
  process.exit(1);
}
