// Only export the public root, never a CA key or a copy of the Caddy data directory.
import { X509Certificate, createHash } from "node:crypto";
import { readFile, rename, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const runtime = join(process.argv[2], ".runtime");
const root = join(runtime, "caddy-data", "echo-eval", "pki", "authorities", "local", "root.crt");
const output = join(runtime, "echo-eval-ca.crt");
let ca;
for (let i = 0; i < 40 && !ca; i++) {
  try {
    ca = new X509Certificate(await readFile(root));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    await sleep(250);
  }
}
if (!ca?.ca || !ca.verify(ca.publicKey)) {
  throw new Error("No valid Echo Eval CA found. Check Caddy startup and storage permissions.");
}
const temporary = output + "." + process.pid;
const pem = ca.toString() + "\n";
await writeFile(temporary, pem, { mode: 0o600, flag: "wx" });
await rename(temporary, output);
console.log("Echo Eval public CA:", output);
console.log("CA file SHA-256:", createHash("sha256").update(pem).digest("hex").toUpperCase());
