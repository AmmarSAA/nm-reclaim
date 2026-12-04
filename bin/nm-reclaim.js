#!/usr/bin/env node
// npx entry point: runs the bundled Python CLI (needs Python 3.11+ on PATH).
"use strict";
const { spawnSync } = require("child_process");
const path = require("path");

const src = path.join(__dirname, "..", "src");
const env = {
  ...process.env,
  PYTHONPATH: [src, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
};
const candidates =
  process.platform === "win32"
    ? [["py", ["-3"]], ["python", []], ["python3", []]]
    : [["python3", []], ["python", []]];

for (const [cmd, pre] of candidates) {
  const r = spawnSync(cmd, [...pre, "-m", "nm_reclaim", ...process.argv.slice(2)], {
    stdio: "inherit",
    env,
  });
  if (r.error && r.error.code === "ENOENT") continue;
  process.exit(r.status === null ? 1 : r.status);
}
console.error("nm-reclaim needs Python 3.11+ on your PATH: https://www.python.org/downloads/");
process.exit(1);
