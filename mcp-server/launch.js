#!/usr/bin/env node
// Cross-platform launcher used by .mcp.json. It selects python3 on Unix and python on Windows,
// then forwards stdio unchanged to the JSON-RPC server.
const { spawnSync } = require("node:child_process");
const path = require("node:path");

const server = path.join(__dirname, "server.py");
const candidates = process.platform === "win32" ? ["python", "py"] : ["python3", "python"];
let selected = null;
for (const candidate of candidates) {
  const check = spawnSync(candidate, ["--version"], { stdio: "ignore" });
  if (!check.error && check.status === 0) {
    selected = candidate;
    break;
  }
}
if (!selected) {
  process.stderr.write("Remote Device Agent requires Python 3.10+ (python3/python).\n");
  process.exit(1);
}
const child = require("node:child_process").spawn(selected, [server], {
  stdio: ["pipe", "pipe", "pipe"],
  cwd: path.dirname(__dirname),
  windowsHide: true,
});
process.stdin.pipe(child.stdin);
child.stdout.pipe(process.stdout);
child.stderr.pipe(process.stderr);
process.on("SIGINT", () => child.kill("SIGINT"));
process.on("SIGTERM", () => child.kill("SIGTERM"));
child.on("error", (error) => {
  process.stderr.write(`Unable to start the Remote Device Agent Python server: ${error.message}\n`);
  process.exit(1);
});
child.on("exit", (code, signal) => process.exit(code ?? (signal ? 1 : 0)));
