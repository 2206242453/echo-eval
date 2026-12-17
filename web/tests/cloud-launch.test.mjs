import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { resolveLaunch } from "../../scripts/cloud_launch.mjs";

const ip = "192.0.2.16";
function setup(t) {
  const dir = mkdtempSync(join(tmpdir(), "echo-launch-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const launch = (env = {}, mode, address) => resolveLaunch({
    ECHO_EVAL_WEB_USER: "tester",
    ECHO_EVAL_WEB_PASSWORD: "ephemeral-test-only",
    ...env,
  }, mode, address, () => ip, dir);
  return { dir, launch };
}

test("new ECS and explicit TLS deployments use one public port and a separate upstream", (t) => {
  const { launch } = setup(t);
  const expected = { mode: "tls", publicIp: ip, port: 8780, upstream: 18780, certificate: "internal" };
  assert.deepEqual(launch(), expected);
  assert.deepEqual(launch({ ECHO_EVAL_PUBLIC_HTTP_IP: ip }, "tls", ip), expected);
  assert.deepEqual(launch({ ECHO_EVAL_TLS_IP: ip, ECHO_EVAL_UPSTREAM_PORT: "9001" }),
    { ...expected, upstream: 9001 });
  assert.throws(() => launch({}, "tls", "invalid"), /IPv4/);
  assert.throws(() => launch({ ECHO_EVAL_WEB_PORT: "0" }), /WEB_PORT/);
  for (const port of ["8780", "08780", "65536", "1.1"]) {
    assert.throws(() => launch({ ECHO_EVAL_UPSTREAM_PORT: port }), /UPSTREAM_PORT/);
  }
});

test("saved HTTP, ACME, external reverse proxy and local modes retain their listeners", (t) => {
  const { launch } = setup(t);
  assert.equal(launch({ ECHO_EVAL_PUBLIC_ORIGIN: "http://" + ip + ":8780" }).mode, "http");
  assert.equal(launch({ ECHO_EVAL_PUBLIC_HTTP_IP: ip }).mode, "http");
  assert.equal(launch({ ECHO_EVAL_PUBLIC_HTTPS_IP: ip }).mode, "https");
  assert.equal(launch({ ECHO_EVAL_PUBLIC_ORIGIN: "https://example.org" }).mode, "local");
  assert.equal(launch({ ECHO_EVAL_CLOUD_LOCAL: "1" }).mode, "local");
  assert.deepEqual(launch({ ECHO_EVAL_TLS_IP: ip }, "http", ip),
    { mode: "http", publicIp: ip, port: 8780, upstream: 8780, certificate: "none" });
});

test("incomplete or unreadable server credentials never silently create a new CA", (t) => {
  const { launch, dir } = setup(t);
  writeFileSync(join(dir, "fullchain.pem"), "invalid cert");
  assert.throws(() => launch(), /Supply both/);
  writeFileSync(join(dir, "privkey.pem"), "invalid key");
  assert.throws(() => launch());
  assert.equal(launch({}, "local").mode, "local");
});
