// Resolve only non-secret launch settings. Never write .env contents to stdout.
import { execFileSync } from "node:child_process";
import { isIPv4 } from "node:net";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { X509Certificate, createPrivateKey } from "node:crypto";
import { pathToFileURL } from "node:url";

function ecsPublicIp() {
  return execFileSync("curl", [
    "-q", "--noproxy", "*", "--fail", "--silent", "--max-time", "2", "--max-filesize", "64",
    "http://169.254.169.254/latest/meta-data/public-ipv4"
  ], { encoding: "utf8", timeout: 3000, stdio: ["ignore", "pipe", "ignore"] }).trim();
}

// A supplied leaf must belong to this IP and key. Never switch to a different
// issuer just because one of the PEM files was lost or incorrectly provisioned.
function identity(directory, ip) {
  const chain = join(directory, "fullchain.pem");
  const key = join(directory, "privkey.pem");
  if (!existsSync(chain) && !existsSync(key)) return "internal";
  if (!existsSync(chain) || !existsSync(key)) {
    throw new Error("Supply both fullchain.pem and privkey.pem under .runtime/https.");
  }
  const leaf = new X509Certificate(readFileSync(chain));
  const now = Date.now();
  if (leaf.ca || !leaf.checkIP(ip) || now < Date.parse(leaf.validFrom) || now >= Date.parse(leaf.validTo)) {
    throw new Error("The HTTPS certificate must be a currently valid server certificate for " + ip + ".");
  }
  if (!leaf.checkPrivateKey(createPrivateKey(readFileSync(key)))) {
    throw new Error("The HTTPS certificate does not match privkey.pem.");
  }
  return "pem";
}

export function resolveLaunch(env, argMode, argIp, detectIp = ecsPublicIp, directory = ".runtime/https") {
  const port = env.ECHO_EVAL_WEB_PORT || "8780";
  const tlsIp = env.ECHO_EVAL_TLS_IP || "";
  const httpsIp = env.ECHO_EVAL_PUBLIC_HTTPS_IP || "";
  const httpIp = env.ECHO_EVAL_PUBLIC_HTTP_IP || "";
  if (!/^\d+$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
    throw new Error("ECHO_EVAL_WEB_PORT must be between 1 and 65535.");
  }
  const user = env.ECHO_EVAL_WEB_USER || "";
  const password = env.ECHO_EVAL_WEB_PASSWORD || "";
  const defaultLogin = user === "admin" && password === "123456";
  if (!user || (!defaultLogin && password.length < 16)) {
    throw new Error("Set the account name and a password of at least 16 characters in .env.");
  }
  const localOnly = env.ECHO_EVAL_CLOUD_LOCAL === "1";
  let mode = argMode || (localOnly ? "local" : tlsIp ? "tls" : httpsIp ? "https" : httpIp ? "http" : "");
  let publicIp = argIp || (mode === "tls" ? tlsIp : mode === "https" ? httpsIp : mode === "http" ? httpIp : "");
  if (mode && mode !== "local" && !isIPv4(publicIp)) {
    throw new Error("Use an IPv4 address for public HTTP or HTTPS.");
  }
  const origin = env.ECHO_EVAL_PUBLIC_ORIGIN || "";
  const defaultOrigin = !origin || /^http:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?\/?$/i.test(origin);
  let directOriginIp = "";
  if (!mode && !defaultOrigin) {
    try {
      const saved = new URL(origin);
      if (saved.protocol === "http:" && isIPv4(saved.hostname) && Number(saved.port || 80) === Number(port)) {
        directOriginIp = saved.hostname;
      }
    } catch { /* Leave an explicitly configured origin for the local listener. */ }
  }
  if (!mode && (defaultOrigin || directOriginIp)) {
    try {
      const metadataIp = detectIp();
      if (isIPv4(metadataIp) && (!directOriginIp || directOriginIp === metadataIp)) {
        mode = directOriginIp ? "http" : "tls";
        publicIp = metadataIp;
      }
    } catch { /* Explicit configuration can be used when metadata is disabled. */ }
    if (!mode) {
      console.error("Public IPv4 not detected for direct access. Listening locally. For HTTPS on the application port, set ECHO_EVAL_TLS_IP in .env.");
    }
  }
  if (!mode) mode = "local";
  let upstream = Number(port);
  let certificate = "none";
  if (mode === "tls") {
    const backend = env.ECHO_EVAL_UPSTREAM_PORT || "18780";
    if (!/^\d+$/.test(backend) || Number(backend) < 1 || Number(backend) > 65535 || Number(backend) === Number(port)) {
      throw new Error("Set ECHO_EVAL_UPSTREAM_PORT to a valid port different from ECHO_EVAL_WEB_PORT.");
    }
    upstream = Number(backend);
    certificate = identity(directory, publicIp);
  }
  return { mode, port: Number(port), publicIp, upstream, certificate };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const { mode, port, publicIp, upstream, certificate } = resolveLaunch(process.env, process.argv[2], process.argv[3]);
    process.stdout.write([mode, port, publicIp, upstream, certificate].join(":"));
  } catch (error) {
    console.error("Cloud configuration error:", error.message);
    process.exitCode = 2;
  }
}
