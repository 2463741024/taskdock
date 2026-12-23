import { spawnSync } from "node:child_process";
import { copyFileSync, cpSync, mkdirSync, rmSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

const source = fileURLToPath(new URL(".", import.meta.url));
const build = resolve(source, "../../../build/ai");
const action = process.argv[2];
mkdirSync(build, { recursive: true });

function run(command, args, cwd = build) {
  const result = spawnSync(command, args, { cwd, stdio: "inherit" });
  if (result.error) throw result.error;
  return result.status ?? 1;
}

for (const name of ["package.json", "package-lock.json"]) {
  copyFileSync(resolve(source, name), resolve(build, name));
}
if (action === "setup") {
  const npm = process.env.npm_execpath;
  if (!npm) throw new Error("Run npm run setup");
  process.exitCode = run(process.execPath, [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]);
} else if (action === "build" || action === "bundle") {
  const stagedSource = resolve(build, "src");
  mkdirSync(stagedSource);
  try {
    cpSync(resolve(source, "src"), stagedSource, { recursive: true });
    copyFileSync(resolve(source, "tsconfig.json"), resolve(build, "tsconfig.json"));
    const args = action === "build"
      ? [resolve(build, "node_modules/typescript/bin/tsc"), "-p", "tsconfig.json", "--outDir", resolve(build, "dist")]
      : [resolve(build, "node_modules/esbuild/bin/esbuild"), "src/bridge.ts", "--bundle",
         "--platform=node", "--target=node24", "--format=esm", `--outfile=${resolve(build, "bridge.mjs")}`];
    process.exitCode = run(process.execPath, args);
  } finally {
    rmSync(stagedSource, { recursive: true, force: true });
  }
} else {
  throw new Error("Expected setup, build or bundle");
}
