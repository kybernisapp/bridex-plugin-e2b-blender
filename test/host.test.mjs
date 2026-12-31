import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createMac, Gone } from "../backends.mjs";
import { BLENDER, MCP_FOR_BLENDER } from "../template/template.mjs";

// The two sides of the protocol together: backends.mjs and the real host/bxhost.py, with the fake launcher,
// probe and clock of its own tests. Every other test of the plugin talks to FakeHost.
const HOST = `
import hashlib, json, sys
from pathlib import Path
from host.bxhost import Host
from host.tests.fake_scene import FakeLauncher, FakeProbe
app, key, versions = sys.argv[1:]
(Path(app) / "versions.json").write_text(versions)
now, probe = [1e6], FakeProbe()
def start(port):
    host = Host({"listen": "127.0.0.1", "port": port, "app_dir": app, "ports_from": 28900,
                 "tokens": {"team-a": hashlib.sha256(key.encode()).hexdigest()}}, FakeLauncher(), probe, clock=lambda: now[0])
    host.start()
    return host
host = start(0)
print(host.port, flush=True)
for line in sys.stdin:
    what, _, value = line.strip().partition(" ")
    if what == "free":
        probe.free = float(value)
    elif what == "pass":
        now[0] += float(value)
    elif what == "restart":
        host.shutdown()
        host = start(host.port)
    host.tick()
    print("done", flush=True)
host.shutdown()
`;

// bxhost.py uses sys.exception()
const python = spawnSync("python3", ["-c", "import sys; print(sys.version_info >= (3, 11))"], { encoding: "utf8" });

test("a scene on the real host, from the opening to the end", { skip: python.stdout?.trim() !== "True" && "needs python3 3.11 or newer", timeout: 10_000 }, async (t) => {
  const versions = { protocol: 1, blender: BLENDER, mcp: MCP_FOR_BLENDER };
  const app = fs.mkdtempSync(path.join(os.tmpdir(), "bxhost-"));
  const host = spawn("python3", ["-c", HOST, app, "key", JSON.stringify(versions)], {
    cwd: fileURLToPath(new URL("..", import.meta.url)),
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
    stdio: ["pipe", "pipe", "inherit"],
  });
  t.after(() => {
    host.kill();
    fs.rmSync(app, { recursive: true, force: true });
  });
  const lines = createInterface({ input: host.stdout })[Symbol.asyncIterator]();
  const url = `http://127.0.0.1:${(await lines.next()).value}`;
  const tell = async (line) => {
    host.stdin.write(`${line}\n`);
    assert.equal((await lines.next()).value, "done");
  };
  const mac = createMac({ hosts: [{ id: "mac-1", url, token: "key" }], versions });
  const open = async () => {
    const { scene, reasons } = await mac.start(600);
    assert.deepEqual(reasons, []);
    return scene;
  };
  const file = (box, method, body) => mac.send(box, "api", `/files?path=${encodeURIComponent("/work/in/стул 1.blend")}`, { method, ...(body ? { body, duplex: "half" } : {}) }, 5000);
  const fresh = { closing: false, reason: null };

  assert.deepEqual(await mac.check(), ["mac-1: ready, 0 of 6 scenes"]);
  const box = await open();
  assert.deepEqual([await mac.touch(box, 600), await mac.status(box)], [fresh, fresh]);
  const blend = Buffer.alloc(3_000_000, "blend");
  assert.equal((await file(box, "PUT", blend)).status, 200);
  assert.ok(blend.equals(Buffer.from(await (await file(box, "GET")).arrayBuffer())));
  // the host passes plain names only: an answer about the path, not about the scene
  assert.equal((await mac.send(box, "api", `/jobs/${encodeURIComponent("a/b")}`, { method: "GET" }, 5000)).status, 404);

  await tell("free 9");
  const closing = { closing: true, reason: "low memory" };
  assert.deepEqual([await mac.touch(box, 600), await mac.status(box)], [closing, closing]);
  assert.equal((await file(box, "GET")).status, 200); // the last save
  await tell("pass 120");
  for (const ask of [() => mac.touch(box, 600), () => mac.status(box), () => file(box, "GET")]) await assert.rejects(ask, (e) => e instanceof Gone && e.reason === "low memory");
  await mac.stop(box); // once more does no harm

  await tell("free 80");
  const next = await open();
  await tell("restart");
  for (const ask of [() => mac.touch(next, 600), () => file(next, "GET")]) await assert.rejects(ask, (e) => e instanceof Gone && e.reason === null);
  await mac.stop(await open());
  assert.deepEqual(await mac.check(), ["mac-1: ready, 0 of 6 scenes"]);
  host.stdin.end();
  assert.equal(await new Promise((done) => host.on("exit", done)), 0);
});
