// The built pages start themselves with small inline scripts. The site's security policy allows no
// inline script except the ones named here by hash, so this prints those hashes for the host's policy.
import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const out = process.argv[2] || "out";
const hashes = new Set();
const walk = (dir) => {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) walk(path);
    else if (entry.name.endsWith(".html")) {
      for (const [, code] of readFileSync(path, "utf8").matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)) {
        if (code) hashes.add(`'sha256-${createHash("sha256").update(code).digest("base64")}'`);
      }
    }
  }
};
walk(out);
process.stdout.write([...hashes].sort().join(" "));
