// Run once on a trusted, built xian-js checkout. Pin the complete runtime input.
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";

if (process.argv.length !== 4)
  throw new Error("Usage: node scripts/pack-matrict-engine.mjs SDK_DIR NEW_BUNDLE");
const sdk = resolve(process.argv[2]);
const output = resolve(process.argv[3]);
const { buildSync } = createRequire(join(sdk, "package.json"))("esbuild");
const { outputFiles, metafile } = buildSync({
  absWorkingDir: sdk,
  entryPoints: ["packages/client/bin/xian-matrict-wallet.mjs"],
  write: false,
  platform: "node",
  format: "esm",
  bundle: true,
  metafile: true,
});
if (outputFiles.length !== 1 || Object.values(metafile.outputs).some(
  o => o.imports.some(i => !i.path.startsWith("node:"))
)) throw new Error("Wallet bundle contains external code");

const digest = data => createHash("sha256").update(data).digest("hex");
const bundle = JSON.stringify({
  node: process.execPath,
  node_sha256: digest(readFileSync(process.execPath)),
  module: outputFiles[0].text,
  wasm: readFileSync(join(sdk, "packages/client/assets/xian_matrict_n50.wasm"), "base64"),
});
writeFileSync(output, bundle, { flag: "wx", mode: 0o600 });
console.log(digest(bundle));
