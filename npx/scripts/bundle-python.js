#!/usr/bin/env node
// Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
// Copyright (c) 2026 agentcasts-mcp contributors
// Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
"use strict";

/**
 * Copies the Python edition's runtime files into npx/python/ so they ship inside the published
 * npm package. Runs automatically on `npm pack`/`npm publish` via the package's "prepack" hook.
 * The bundled copy is git-ignored; running from a repo clone reads ../mcp directly instead.
 */

const fs = require("fs");
const path = require("path");

const srcDir = path.join(__dirname, "..", "..", "mcp");
const outDir = path.join(__dirname, "..", "python");
const FILES = ["agentcasts_mcp.py", "ui.html", "requirements.txt"];

fs.mkdirSync(outDir, { recursive: true });

let copied = 0;
for (const f of FILES) {
  const src = path.join(srcDir, f);
  if (fs.existsSync(src)) {
    fs.copyFileSync(src, path.join(outDir, f));
    copied++;
  } else {
    console.warn(`bundle-python: WARNING missing ${src}`);
  }
}

if (!fs.existsSync(path.join(outDir, "agentcasts_mcp.py"))) {
  console.error("bundle-python: FATAL agentcasts_mcp.py was not bundled; aborting.");
  process.exit(1);
}

console.log(`bundle-python: copied ${copied} file(s) into ${path.relative(process.cwd(), outDir)}`);
