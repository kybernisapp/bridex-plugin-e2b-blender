import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { createMac, Gone, Unreachable } from "../backends.mjs";
import { templateName } from "../template/template.mjs";
import { E2B_KEY, START, until, world } from "./fakes.mjs";

/** Everything E2B was asked, one line per request. The plugin's own Python (sandbox/) is long: only its label is kept. */
const said = (e2b) =>
  e2b.requests.map((r) => {
    const key = r.headers["X-API-KEY"] ? "api-key" : r.headers["e2b-traffic-access-token"];
    const body = r.body.replace(/"code":"import json\\nARGS(?:[^"\\]|\\.)*"/, '"code":"<sandbox/>"');
    return `${key} ${r.method} ${r.url.replace("https://", "")}${body ? ` ${body}` : ""}`;
  });

const ANSWERS = [
  "job bj-1 (live scene): done after 1 s",
  "job bj-2 (live scene): done after 1 s",
  "artifacts/in/chair.png → /work/in/chair.png (7 B)",
  "<image>\nfront: artifacts/blender/task-1/previews/preview-1-front-clay.png (800×600, clay, 1.5 s)",
  "ran get_scene_info",
  "background job started: job bj-5. END your run now; you will be woken in this conversation when it finishes (blender_job to check or cancel).",
  "job bj-5 (blender -b): done after 42 s\nstdout:\nrendered",
  "pulled 1 file(s) into artifacts:\nartifacts/blender/task-1/chair.png (0 KB)",
  "saved scene: artifacts/blender/task-1/out/chair.blend\nsandbox stopped after 0.5 min",
];

// the first answer of a scene also says where it is (texts.test.mjs)
const ON_MAC = "[This scene runs on a Mac with a GPU: Cycles renders use it whatever device the script sets.]\n";
const inCloud = (reason) => `[This scene runs in the cloud without a GPU — the Mac did not take it: ${reason}.]\n`;

/** One task from the first call to the stop: all the ways the plugin talks to a scene. */
async function fullCycle(w, plugin) {
  const file = w.artifact("in/chair.png");
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, "texture");
  const answers = [];
  const call = async (...args) => answers.push(await plugin.call(...args));
  await call("blender_python", { code: "print(1)" });
  await call("blender_python", { code: "print(2)" });
  await call("blender_push", { paths: ["artifacts/in/chair.png"] });
  await call("blender_preview", { views: ["front"] });
  await call("blender_tool", { name: "get_scene_info" });
  await call("blender_python", { code: "# long", background: true });
  await w.pass(10);
  await w.pass(10); // the poller asks about the job, the watcher keeps the sandbox up
  const scene = [...w.e2b.sandboxes.values(), ...(w.mac?.scenes.values() ?? [])][0];
  const job = [...scene.jobs.values()].at(-1).id;
  scene.finish(job);
  await w.pass(10);
  await until("the wake", () => w.wakes.length === 1);
  await call("blender_job", { job_id: job });
  await call("blender_pull", { paths: ["/work/in"] });
  await call("blender_stop", { save_blend: "chair" });
  return answers;
}

const EXTEND = 'api-key POST api.e2b.app/sandboxes/sbx1/timeout {"timeout":1200}';
const START_SANDBOX = `api-key POST api.e2b.app/sandboxes {"templateID":"${templateName()}","timeout":1200,"secure":true,"network":{"allow_public_traffic":false},"metadata":{"bridex_workspace":"team-a","bridex_agent":"modeler","bridex_task":"task-1"}}`;
const API = "8001-sbx1.e2b.app";
const MCP = "traffic-sbx1 POST 8000-sbx1.e2b.app/mcp";

// recorded with the index.mjs of 0.4.0, before the plugin knew about Macs
test("without Macs: the requests and the answers of 0.4.0", async (t) => {
  const w = world(t);
  const answers = await fullCycle(w, await w.plugin());
  assert.deepEqual(said(w.e2b), [
    "api-key GET api.e2b.app/templates",
    START_SANDBOX,
    `traffic-sbx1 POST ${API}/exec {"code":"print(1)","sync_s":150,"label":"inline"}`,
    EXTEND,
    EXTEND,
    `traffic-sbx1 POST ${API}/exec {"code":"print(2)","sync_s":150,"label":"inline"}`,
    EXTEND,
    EXTEND,
    `traffic-sbx1 PUT ${API}/files?path=%2Fwork%2Fin%2Fchair.png texture`,
    EXTEND,
    EXTEND,
    `traffic-sbx1 POST ${API}/exec {"code":"<sandbox/>","sync_s":30,"label":"preview camera: front"}`,
    `traffic-sbx1 POST ${API}/screenshot {"max_size":800}`,
    `traffic-sbx1 POST ${API}/exec {"code":"<sandbox/>","sync_s":30,"label":"preview camera: restore"}`,
    `traffic-sbx1 GET ${API}/files?path=%2Fwork%2Fpreviews%2Fpreview-1.png`,
    EXTEND,
    EXTEND,
    `${MCP} {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"bridex-e2b-blender","version":"0.1.0"}}}`,
    `${MCP} {"jsonrpc":"2.0","method":"notifications/initialized"}`,
    `${MCP} {"jsonrpc":"2.0","id":${START},"method":"tools/call","params":{"name":"get_scene_info","arguments":{"user_prompt":""}}}`,
    EXTEND,
    EXTEND,
    `traffic-sbx1 POST ${API}/spawn {"code":"import bpy\\n# long","argv":[],"scene":"current","cwd":"/work","label":"inline","sync_s":150}`,
    EXTEND,
    `traffic-sbx1 GET ${API}/jobs/bj-5`,
    `traffic-sbx1 GET ${API}/jobs/bj-5`,
    EXTEND,
    `traffic-sbx1 GET ${API}/jobs/bj-5`,
    EXTEND,
    `traffic-sbx1 GET ${API}/jobs/bj-5`,
    EXTEND,
    `traffic-sbx1 GET ${API}/ls?path=%2Fwork%2Fin`,
    `traffic-sbx1 GET ${API}/files?path=%2Fwork%2Fin%2Fchair.png`,
    EXTEND,
    `traffic-sbx1 POST ${API}/exec {"code":"import bpy, os\\nos.makedirs('/work/out', exist_ok=True)\\nbpy.ops.wm.save_as_mainfile(filepath=\\"/work/out/chair.blend\\", copy=True)","sync_s":120}`,
    `traffic-sbx1 GET ${API}/files?path=%2Fwork%2Fout%2Fchair.blend`,
    "api-key DELETE api.e2b.app/sandboxes/sbx1",
  ]);
  assert.deepEqual(answers, ANSWERS);
  assert.deepEqual(w.usage, [
    { workspace: "team-a", agent: "modeler", kind: "e2b:blender", model: templateName(), costUsd: (30 / 3600) * 0.33, units: 30, unit: "s", taskId: "task-1" },
  ]);
  assert.deepEqual(w.logs, [
    `info: e2b-blender active: template ${templateName()}, idle 1200s, inline up to 150s`,
    "info: sandbox sbx1 started for @modeler in 0 ms",
    "info: sandbox sbx1 for @modeler ended (blender_stop) after 30s",
  ]);
});

test("without Macs: the timers of 0.4.0", async (t) => {
  const w = world(t);
  const plugin = await w.plugin({ max_life_s: 3000 });
  /** What E2B is asked while `work` runs, without the bodies. */
  const during = async (work) => {
    w.e2b.requests.length = 0;
    await work();
    return w.e2b.requests.map((r) => `${r.method} ${r.url.replace("https://", "")}`);
  };
  const SAVE = (id) => [
    `POST api.e2b.app/sandboxes/${id}/timeout`,
    `POST 8001-${id}.e2b.app/exec`,
    `GET 8001-${id}.e2b.app/files?path=%2Fwork%2F.bridex%2Fautosave.blend`,
  ];

  // idle, with a scene worth saving
  await plugin.call("blender_python", { code: "print(1)" });
  assert.deepEqual(await during(() => w.pass(1100)), [...SAVE("sbx1"), "DELETE api.e2b.app/sandboxes/sbx1"]);
  assert.match(await plugin.call("blender_tool", { name: "get_scene_info" }), /^\[A NEW sandbox was started: the previous one stopped \(idle 1200s\)\..*artifacts\/blender\/task-1\/autosave\.blend/);
  // idle, nothing to save
  assert.deepEqual(await during(() => w.pass(1240)), ["GET api.e2b.app/sandboxes/sbx2", "DELETE api.e2b.app/sandboxes/sbx2"]);
  // the longest life
  await plugin.call("blender_python", { code: "print(1)" });
  for (let i = 0; i < 2; i++) {
    await w.pass(1000);
    await plugin.call("blender_python", { code: "print(1)" });
  }
  assert.deepEqual(await during(() => w.pass(900)), SAVE("sbx3"));
  assert.deepEqual(await during(() => w.pass(120)), ["DELETE api.e2b.app/sandboxes/sbx3"]);
  // E2B forgot the sandbox
  await plugin.call("blender_python", { code: "print(1)" });
  w.e2b.sandboxes.clear();
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /^\[A NEW sandbox was started: the previous one stopped \(gone\)/);
  assert.deepEqual(w.usage.map((u) => u.kind), Array(4).fill("e2b:blender"));
});

const SCENE = "mac-000000000001";
const REFUSED = (reason) => (res) => {
  res.writeHead(503, { "content-type": "application/json" }).end(JSON.stringify({ reason }));
};

test("a Mac with room gets the scene and all its requests, E2B none", async (t) => {
  const w = world(t);
  const mac = (w.mac = await w.host());
  const answers = await fullCycle(w, await w.plugin({ mac_hosts: [mac.config] }));

  assert.deepEqual(said(w.e2b), ["api-key GET api.e2b.app/templates"]);
  assert.deepEqual(answers, [ON_MAC + ANSWERS[0], ...ANSWERS.slice(1)]);
  const EXTEND = `POST /scenes/${SCENE}/timeout`;
  assert.deepEqual(mac.lines.filter((l) => l !== EXTEND), [
    "GET /health",
    "POST /scenes",
    `POST /scenes/${SCENE}/api/exec`,
    `POST /scenes/${SCENE}/api/exec`,
    `PUT /scenes/${SCENE}/api/files?path=%2Fwork%2Fin%2Fchair.png`,
    `POST /scenes/${SCENE}/api/exec`,
    `POST /scenes/${SCENE}/api/screenshot`,
    `POST /scenes/${SCENE}/api/exec`,
    `GET /scenes/${SCENE}/api/files?path=%2Fwork%2Fpreviews%2Fpreview-1.png`,
    `POST /scenes/${SCENE}/mcp`,
    `POST /scenes/${SCENE}/mcp`,
    `POST /scenes/${SCENE}/mcp`,
    `POST /scenes/${SCENE}/api/spawn`,
    ...Array(4).fill(`GET /scenes/${SCENE}/api/jobs/bj-5`),
    `GET /scenes/${SCENE}/api/ls?path=%2Fwork%2Fin`,
    `GET /scenes/${SCENE}/api/files?path=%2Fwork%2Fin%2Fchair.png`,
    `POST /scenes/${SCENE}/api/exec`,
    `GET /scenes/${SCENE}/api/files?path=%2Fwork%2Fout%2Fchair.blend`,
    `DELETE /scenes/${SCENE}`,
  ]);
  assert.deepEqual(JSON.parse(mac.requests[1].body), {
    timeout: 1200,
    ...mac.versions,
  });
  assert.deepEqual(JSON.parse(mac.requests.find((r) => r.path.endsWith("/timeout")).body), { timeout: 1200 });
  for (const r of mac.requests) {
    assert.equal(r.headers.authorization, `Bearer ${mac.token}`);
    assert.ok(!JSON.stringify(r).includes(E2B_KEY) && !("e2b-traffic-access-token" in r.headers));
  }
  assert.deepEqual(w.usage.map((u) => [u.kind, u.costUsd, u.units, u.unit]), [["mac:blender", 0, 30, "s"]]);
});

for (const [name, spoil, reason] of [
  ["says 503", (mac) => (mac.onOpen = REFUSED("6 of 6 scenes are open")), "6 of 6 scenes are open"],
  ["says 409", (mac) => (mac.onOpen = (res) => void res.writeHead(409).end('{"reason": "the host has blender 5.2.2"}')), "the host has blender 5.2.2"],
  ["says in /health that it is full", (mac) => (mac.full = "3 jobs are running"), "3 jobs are running"],
  ["has another Blender", (mac) => (mac.versions = { ...mac.versions, blender: "5.2.2" }), "Blender 5.2.2, needs 5.3.1"],
  ["breaks the connection", (mac) => (mac.mode = "reset"), "no connection"],
  ["breaks the connection while it opens the scene", (mac) => (mac.onOpen = (res) => void res.socket.resetAndDestroy()), "no connection"],
  ["is switched off", (mac) => mac.close(), "no connection"],
  ["does not know the key", (mac) => (mac.token = "another"), "HTTP 401"],
  ["fails without a reason", (mac) => (mac.onOpen = (res) => void res.writeHead(502).end("<html>")), "HTTP 502"],
])
  test(`a Mac that ${name}: the scene opens in the cloud`, async (t) => {
    const w = world(t);
    const mac = await w.host();
    const plugin = await w.plugin({ mac_hosts: [mac.config] });
    spoil(mac);
    assert.equal(await plugin.call("blender_python", { code: "print(1)" }), inCloud(/^(no connection|HTTP)/.test(reason) ? "no answer" : reason) + ANSWERS[0]);
    assert.equal(w.e2b.started, 1);
    assert.equal(w.state()["team-a:task-1"].place, "cloud");
    const log = w.logs.find((l) => l.includes("mac-1"));
    assert.ok(log?.includes(reason), `${log} names the reason`);
  });

test("a silent Mac costs 3 s, and is left alone for 60 s", async (t) => {
  const w = world(t);
  const mac = await w.host();
  mac.mode = "silent";
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  const t0 = performance.now();
  await plugin.call("blender_python", { code: "print(1)" });
  const took = performance.now() - t0;
  assert.ok(took > 2900 && took < 3500, `took ${took} ms`);
  assert.equal(w.e2b.started, 1);

  mac.mode = "up";
  await w.pass(59);
  await plugin.call("blender_python", { code: "print(1)" }, "task-2");
  assert.deepEqual([w.e2b.started, mac.lines.length], [2, 1]);
  await w.pass(2);
  await plugin.call("blender_python", { code: "print(1)" }, "task-3");
  assert.deepEqual([w.e2b.started, mac.scenes.size], [2, 1]);
});

test("a Mac without room is asked again at once", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  mac.onOpen = REFUSED("no room");
  await plugin.call("blender_python", { code: "print(1)" });
  mac.onOpen = null;
  await plugin.call("blender_python", { code: "print(1)" }, "task-2");
  assert.deepEqual([w.e2b.started, mac.scenes.size], [1, 1]);
});

test("the first Mac is full: the second one takes the scene", async (t) => {
  const w = world(t);
  const [one, two] = [await w.host("mac-1"), await w.host("mac-2")];
  one.full = "6 of 6 scenes are open";
  const plugin = await w.plugin({ mac_hosts: [one.config, two.config] });
  await plugin.call("blender_python", { code: "print(1)" });
  assert.deepEqual([one.lines, two.scenes.size, w.e2b.started], [["GET /health"], 1, 0]);
  assert.equal(w.state()["team-a:task-1"].host, "mac-2");
  assert.ok(two.requests.every((r) => r.headers.authorization === "Bearer key-of-mac-2"));
});

test("the template matters only when a scene goes to the cloud", async (t) => {
  const w = world(t);
  w.e2b.built = false;
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  assert.equal(await plugin.call("blender_python", { code: "print(1)" }), ON_MAC + ANSWERS[0]);
  mac.full = "no room";
  assert.match(await plugin.call("blender_python", { code: "print(1)" }, "task-2"), /^error: The Blender sandbox template is being built in this instance's E2B account/);
});

test("after a restart the task goes on in its scene, and its job still wakes the agent", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const before = await w.plugin({ mac_hosts: [mac.config] });
  await before.call("blender_python", { code: "# long", background: true });
  before.stop();

  const after = await w.plugin({ mac_hosts: [mac.config] });
  await after.call("blender_python", { code: "print(1)" });
  assert.equal(mac.count("POST /scenes"), 1);
  mac.scenes.get(SCENE).finish("bj-1");
  await w.pass(10);
  assert.deepEqual(w.settled.map((s) => s.status), ["succeeded"]);
  assert.equal(w.wakes.length, 1);
  assert.equal(w.e2b.started, 0);
});

test("two first calls of a task at once open one scene", async (t) => {
  for (const hosts of [1, 0]) {
    await t.test(hosts ? "on a Mac" : "in the cloud", async (t) => {
      const w = world(t);
      const mac = await w.host();
      const plugin = await w.plugin({ mac_hosts: hosts ? [mac.config] : [] });
      const both = () => Promise.all([plugin.call("blender_python", { code: "print(1)" }), plugin.call("blender_python", { code: "print(2)" })]);
      await both();
      assert.deepEqual([mac.count("POST /scenes"), w.e2b.started], hosts ? [1, 0] : [0, 1]);
      // the same when the scene is gone and both calls find that out
      if (hosts) mac.shut(SCENE, "low memory");
      else w.e2b.sandboxes.clear();
      await both();
      assert.deepEqual([mac.count("POST /scenes"), w.e2b.started], hosts ? [2, 0] : [0, 2]);
      assert.equal([...(hosts ? mac.scenes : w.e2b.sandboxes).values()][0].jobs.size, 2);
      assert.equal(w.usage.length, 1);
    });
  }
});

test("a sandbox kept by 0.2.7 is served in the cloud", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const old = await w.plugin();
  await old.call("blender_python", { code: "print(1)" });
  old.stop();
  const state = w.state();
  delete state["team-a:task-1"].place;
  fs.writeFileSync(w.stateFile, JSON.stringify(state));

  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "print(2)" });
  await plugin.call("blender_stop");
  assert.deepEqual([w.e2b.started, w.e2b.sandboxes.size, mac.lines], [1, 0, []]);
  assert.equal(w.usage[0].kind, "e2b:blender");
});

test("a scene its Mac has closed is replaced, one whose Mac is silent is kept", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "print(1)" });
  mac.mode = "reset";
  assert.equal(await plugin.call("blender_python", { code: "print(1)" }), "error: the Mac running this scene does not answer — try again in a minute");
  assert.equal(w.state()["team-a:task-1"].id, SCENE);
  mac.mode = "up";
  mac.shut(SCENE, "low memory");
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /^\[A NEW sandbox was started/);
  assert.deepEqual([mac.count("POST /scenes"), w.e2b.started], [2, 0]);
});

test("a call that learns late that its scene is gone goes on in the next one", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "print(1)" });
  mac.shut(SCENE, "low memory");
  let release;
  const held = new Promise((done) => (release = done));
  mac.hold = () => ((mac.hold = () => {}), held);
  const before = mac.requests.length;
  const late = plugin.call("blender_python", { code: "print(1)" });
  await until("the late call", () => mac.requests.length > before);
  await plugin.call("blender_python", { code: "print(1)" });
  release();
  await late;
  assert.equal(mac.count("POST /scenes"), 2);
  assert.equal(w.state()["team-a:task-1"].id, "mac-000000000002");
  assert.equal(w.usage.length, 1);
});

test("a call while the watcher stops an idle scene gets a new one and the way to the saved one", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "print(1)" });
  let stopped;
  const stop = new Promise((done) => (stopped = done));
  mac.hold = (req) => req.method === "DELETE" && stop;
  const passing = w.pass(1100);
  await until("the stop", () => mac.closed.has(SCENE));
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /\(idle 1200s\).*autosave\.blend/);
  stopped();
  await passing;
  await plugin.call("blender_python", { code: "print(1)" });
  assert.equal(mac.count("POST /scenes"), 2);
  assert.equal(w.usage.length, 1);
});

test("blender_stop on a Mac that takes long to stop: nobody is told that the job failed", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "# long", background: true });
  let stopped;
  const stop = new Promise((done) => (stopped = done));
  mac.hold = (req) => req.method === "DELETE" && stop;
  const stopping = plugin.call("blender_stop");
  await until("the stop", () => mac.closed.has(SCENE));
  const next = await plugin.call("blender_python", { code: "print(1)" });
  const passing = w.pass(10); // the poller looks after the job
  stopped();
  const answer = await stopping;
  await passing;
  assert.deepEqual(w.wakes, []);
  assert.equal(next, ON_MAC + ANSWERS[0]); // no notice about a lost sandbox
  assert.equal(answer, "sandbox stopped after 0 min");
  assert.deepEqual(w.settled.map((s) => s.error), ["sandbox stopped by blender_stop"]);
  assert.equal(w.usage.length, 1);
  assert.ok(w.logs.some((l) => l.includes(`${SCENE} for @modeler ended (blender_stop)`)));
});

test("an opening that failed for two calls at once does not stand in the way of the next", async (t) => {
  const w = world(t);
  w.e2b.built = false;
  const mac = await w.host();
  mac.full = "no room";
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  const both = () => Promise.all([plugin.call("blender_python", { code: "print(1)" }), plugin.call("blender_python", { code: "print(2)" })]);
  for (const answer of await both()) assert.match(answer, /^error: The Blender sandbox template is being built/);
  assert.equal(mac.count("GET /health"), 1);
  mac.full = null;
  assert.deepEqual((await both()).map((a) => a.replace(ON_MAC, "")).sort(), ANSWERS.slice(0, 2));
  assert.equal(mac.count("POST /scenes"), 1);
});

test("the log says why a Mac does not answer, without its key", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "# long", background: true });
  const key = mac.token;
  mac.token = "changed";
  await plugin.call("blender_job");
  await w.pass(20);
  const warned = (start) => w.logs.find((l) => l.startsWith(`warn: ${start}`));
  for (const start of ["call: ", `watch ${SCENE}`]) assert.match(warned(start) ?? "", /does not answer.*\(HTTP 401\)$/);
  assert.ok(!w.logs.join().includes(key));
});

test("a Mac taken out of the settings: its scenes are gone, their jobs end, the task goes on in the cloud", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const before = await w.plugin({ mac_hosts: [mac.config] });
  await before.call("blender_python", { code: "# long", background: true });
  before.stop();
  mac.requests.length = 0;

  const after = await w.plugin();
  await w.pass(30);
  assert.deepEqual(w.settled.map((s) => s.status), ["failed"]);
  await after.call("blender_python", { code: "print(1)" });
  assert.deepEqual([mac.lines, w.e2b.started], [[], 1]);
});

test("a scene on a Mac has its own longest life", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config], max_life_s: 600, mac_max_life_s: 3600 });
  await plugin.call("blender_python", { code: "print(1)" });
  await w.pass(1000);
  // no word about a new sandbox (the saves on schedule take job numbers, too)
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /^job bj-\d+ \(live scene\): done/);
  await w.pass(1000);
  await plugin.call("blender_python", { code: "print(1)" });
  await w.pass(1000);
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /stops in 10 min — its longest life is 60 min/);
  await w.pass(620);
  assert.equal(mac.closed.get(SCENE), "deleted");
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /\(max life 3600s\).*autosave\.blend/);
});

test("keys come from the environment and stay out of logs, answers and files", async (t) => {
  const w = world(t);
  const mac = await w.host();
  process.env.TEST_MAC_TOKEN = mac.token;
  t.after(() => delete process.env.TEST_MAC_TOKEN);
  const url = mac.url;
  const plugin = await w.plugin({
    mac_hosts: [
      { id: "no-url", token: "secret-1" },
      { id: "ftp", url: "ftp://192.0.2.10", token: "secret-2" },
      { id: "login", url: "http://user:secret-3@192.0.2.10", token: "secret-3" },
      { id: "no-token", url, token: "${TEST_NOT_SET}" },
      { id: "two-lines", url, token: "secret-4\nsecret-5" },
      { url, token: "secret-6" },
      { ...mac.config, url: `${url}/`, token: "${TEST_MAC_TOKEN}" },
      { ...mac.config, token: "secret-7" },
      null,
    ],
  });
  for (const id of ["no-url", "ftp", "login", "no-token", "two-lines", "mac-1"]) assert.equal(w.logs.filter((l) => l.startsWith("warn") && l.includes(id)).length, 1, id);
  assert.equal(w.logs.filter((l) => l.startsWith("warn")).length, 8);

  const answers = [await plugin.call("blender_python", { code: "print(1)" })];
  assert.equal(mac.scenes.size, 1);
  mac.token = "changed";
  answers.push(await plugin.call("blender_python", { code: "print(1)" }));
  answers.push(await plugin.call("blender_python", { code: "print(1)" }, "task-2"));
  assert.equal(w.e2b.started, 1);
  const files = fs.readdirSync(path.dirname(w.stateFile)).map((f) => fs.readFileSync(path.join(path.dirname(w.stateFile), f), "utf8"));
  const seen = JSON.stringify([answers, w.logs, files, w.usage, w.e2b.requests.map((r) => ({ ...r, headers: { ...r.headers, "X-API-KEY": "" } }))]);
  assert.ok(!/secret-|key-of-|e2b-key/.test(seen), seen);
});

test("mac_hosts that is not a list is named and ignored", async (t) => {
  const w = world(t);
  await w.plugin({ mac_hosts: "http://192.0.2.10:8790" });
  assert.ok(w.logs.some((l) => l.startsWith("warn") && l.includes("mac_hosts")));
});

/** createMac with a Mac that answers `answer(method, path)`: [status, body], or an error to throw. */
function macWith(answer, options = {}) {
  const asked = [];
  const mac = createMac({
    hosts: [{ id: "mac-1", url: "http://192.0.2.10:8790", token: "key" }],
    versions: { protocol: 1, blender: "5.3.1", mcp: "2.7.0" },
    fetch: async (url, init) => {
      asked.push({ line: `${init.method} ${url}`, body: init.body });
      const a = answer(init.method, new URL(url).pathname);
      if (a instanceof Error) throw a;
      return new Response(typeof a[1] === "string" ? a[1] : JSON.stringify(a[1]), { status: a[0] });
    },
    ...options,
  });
  return { mac, asked };
}

test("createMac: touch, status and stop", async () => {
  const box = { id: SCENE, place: "mac", host: "mac-1" };
  let now = [200, { id: SCENE, status: "up", reason: null }];
  const { mac, asked } = macWith(() => now);
  assert.deepEqual(await mac.touch(box, 90_000), { closing: false, reason: null });
  assert.deepEqual(asked.pop(), { line: `POST http://192.0.2.10:8790/scenes/${SCENE}/timeout`, body: '{"timeout":86400}' });
  now = [200, { id: SCENE, status: "closing", reason: "low memory" }];
  assert.deepEqual(await mac.status(box), { closing: true, reason: "low memory" });
  assert.equal(asked.pop().line, `GET http://192.0.2.10:8790/scenes/${SCENE}`);
  now = [200, { ok: true }];
  await mac.stop(box);
  assert.equal(asked.pop().line, `DELETE http://192.0.2.10:8790/scenes/${SCENE}`);

  for (const [answer, type, reason] of [
    [[410, { reason: "low memory" }], Gone, "low memory"],
    [[404, { error: "no such scene" }], Gone, null],
    [[401, { error: "unknown key" }], Unreachable],
    // a 404 of something else says nothing about the scene
    [[404, { error: "not found" }], Unreachable],
    [[404, "<html>"], Unreachable],
    [[502, "<html>"], Unreachable],
    [new TypeError("fetch failed"), Unreachable],
    // something else answers there
    [[200, "<html>"], Unreachable],
    [[200, { id: "mac-000000000002", status: "up" }], Unreachable],
  ]) {
    now = answer;
    for (const ask of [() => mac.touch(box, 60), () => mac.status(box), () => mac.stop(box)])
      await assert.rejects(ask, (e) => e instanceof type && (type !== Gone || e.reason === reason));
  }
  for (const ask of [() => mac.touch({ ...box, host: "mac-9" }, 60), async () => mac.endpoint({ ...box, host: "mac-9" }, "api")]) await assert.rejects(ask, Gone);
});

test("createMac: only a Mac that did not answer is left alone, for 60 s", async () => {
  let time = 0;
  let now = [500, "oops"];
  let last;
  const { mac, asked } = macWith(() => now, { now: () => time });
  const asks = async () => {
    asked.length = 0;
    const { scene, reasons } = await mac.start(60);
    assert.equal(scene, null);
    last = reasons;
    return asked.length;
  };
  assert.equal(await asks(), 1);
  assert.deepEqual(last, [{ id: "mac-1", reason: "HTTP 500", brief: "no answer" }]);
  time = 59_000;
  assert.equal(await asks(), 0);
  assert.deepEqual(last, [{ id: "mac-1", reason: "HTTP 500", brief: "no answer" }]);
  time = 61_000;
  now = [503, { reason: "no room" }];
  assert.equal(await asks(), 1);
  assert.equal(await asks(), 1);
  // something else listens there
  now = [200, "<html>"];
  assert.equal(await asks(), 1);
  assert.equal(await asks(), 0);
});

test("createMac: opening a scene may take 40 s, not more", async (t) => {
  const limits = [];
  // the 40 s are over at once
  t.mock.method(AbortSignal, "timeout", (ms) => (limits.push(ms), ms === 40_000 ? AbortSignal.abort(new DOMException("over", "TimeoutError")) : new AbortController().signal));
  const mac = createMac({
    hosts: [{ id: "mac-1", url: "http://192.0.2.10:8790", token: "key" }],
    versions: { protocol: 1 }, // the others are missing on both sides, which is the same
    fetch: async (url, { signal }) => {
      signal.throwIfAborted();
      return Response.json({ ok: true, protocol: 1, accepting: true });
    },
  });
  assert.deepEqual(await mac.start(60), { scene: null, reasons: [{ id: "mac-1", reason: "no answer in 40 s", brief: "no answer" }] });
  assert.deepEqual(limits, [3_000, 40_000]);
});

test("createMac: a redirect is not followed", async (t) => {
  const seen = [];
  const server = http.createServer((req, res) => {
    seen.push(req.url);
    if (req.url === "/login") res.end('{"ok": true, "id": "' + SCENE + '"}');
    else res.writeHead(302, { location: "/login" }).end();
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  t.after(() => (server.closeAllConnections(), server.close()));
  const mac = createMac({ hosts: [{ id: "mac-1", url: `http://127.0.0.1:${server.address().port}`, token: "key" }], versions: {} });
  await assert.rejects(mac.status({ id: SCENE, host: "mac-1" }), Unreachable);
  assert.deepEqual(seen, [`/scenes/${SCENE}`]);
});

test("an id from the agent stays one part of the address", async (t) => {
  for (const [name, id] of [["another door of the scene", "../files?path=/work/secret"], ["a query", "bj-1?x=1"], ["more than one part", "bj-1/cancel"]])
    await t.test(name, async (t) => {
      const w = world(t);
      const mac = await w.host();
      const plugin = await w.plugin({ mac_hosts: [mac.config] });
      await plugin.call("blender_python", { code: "print(1)" });
      mac.scenes.get(SCENE).files.set("/work/secret", Buffer.from("not for a job"));
      for (const cancel of [false, true]) {
        const answer = await plugin.call("blender_job", { job_id: id, cancel });
        assert.match(answer, /^error: sandbox /);
        assert.equal(mac.lines.findLast((l) => l.includes("/api/")), `${cancel ? "POST" : "GET"} /scenes/${SCENE}/api/jobs/${encodeURIComponent(id)}${cancel ? "/cancel" : ""}`);
      }
    });
});
