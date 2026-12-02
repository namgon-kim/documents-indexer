// Runs the web tests: every `src/**/*.test.ts(x)` is bundled with esbuild (the one Vite already uses, so TSX
// components are tested as they are) into a temporary folder and run with node's test runner.
import { spawnSync } from "node:child_process";
import { mkdtempSync, readdirSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { build } from "esbuild";

const root = new URL("..", import.meta.url).pathname;
const tests = readdirSync(join(root, "src"), { recursive: true })
  .filter(name => /\.test\.tsx?$/.test(name)).map(name => join(root, "src", name));
const out = mkdtempSync(join(tmpdir(), "web-tests-"));
try {
  await build({ entryPoints: tests, outdir: out, bundle: true, platform: "node", format: "cjs", jsx: "automatic",
                outExtension: { ".js": ".cjs" }, logLevel: "warning",
                // React is bundled in, one copy for the components and the renderer of each test file.
                define: { "process.env.NODE_ENV": '"development"' } });
  const files = readdirSync(out, { recursive: true }).filter(name => name.endsWith(".test.cjs")).map(name => join(out, name));
  const result = spawnSync(process.execPath, ["--test", ...files], { stdio: "inherit" });
  process.exitCode = result.status ?? 1;
} finally {
  rmSync(out, { recursive: true, force: true });
}
