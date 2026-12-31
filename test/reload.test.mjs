import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { until, world } from "./fakes.mjs";

/**
 * A changed setting: the host stops the plugin (onShutdown) and activates a new copy in the same process, with the
 * same state folder. Calls under way in the old copy go on there.
 */

const SCENE = "mac-000000000001";
const SECOND = "mac-000000000002";
const KEY = "team-a:task-1";
const SAVE = "artifacts/blender/task-1/autosave.blend";
const DAY = 24 * 3600;

const gate = () => {
  let open;
  const shut = new Promise((done) => (open = done));
  return { shut, open };
};

/** A task on a Mac or in the cloud whose requests can be held back by the end of their address. */
async function setUp(t, onMac = true, config = {}) {
  const w = world(t);
  const mac = await w.host();
  const settings = { mac_hosts: onMac ? [mac.config] : [], ...config };
  const start = () => w.plugin(settings);
  const seen = [];
  return {
    w,
    mac,
    start,
    old: await start(),
    seen,
    scene: () => [...(onMac ? mac.scenes : w.e2b.sandboxes).values()][0],
    /** Holds back the answers to requests that end so. */
    hold(end) {
      const answer = gate();
      const look = (p) => p.endsWith(end) && (seen.push(p), answer.shut);
      if (onMac) mac.hold = (req) => look(req.url);
      else w.e2b.hold = (u) => look(u.pathname + u.search);
      return () => {
        mac.hold = () => {};
        w.e2b.hold = null;
        answer.open();
      };
    },
  };
}

const work = (plugin, code = "print(1)", task) => plugin.call("blender_python", { code }, task);
const endedFile = (w) => path.join(path.dirname(w.stateFile), "ended.json");

for (const onMac of [true, false]) {
  const where = onMac ? "on a Mac" : "in the cloud";

  test(`${where}: a call that detaches after the reload wakes the agent when its work is done`, async (t) => {
    const { w, old, start, hold, seen, scene } = await setUp(t, onMac);
    const go = hold("/exec");
    const working = work(old, "# long");
    await until("the call", () => seen.length);
    old.stop();
    await start();
    go();
    assert.match(await working, /still running after 1 s — detached: job bj-1\. END your run now; you will be woken/);
    await w.pass(20);
    assert.deepEqual(w.wakes, []);
    scene().finish("bj-1");
    await w.pass(20);
    assert.deepEqual([w.settled.map((s) => s.status), w.wakes.length], [["succeeded"], 1]);
    assert.match(w.wakes[0].prompt, /^Blender job bj-1 \(inline\) finished — task task-1/);
  });

  for (const [name, call] of [
    ["code", (p) => work(p)],
    ["a tool that builds", (p) => p.call("blender_tool", { name: "import_asset" })],
  ])
    test(`${where}: what ${name} built during the reload is saved before the scene stops`, async (t) => {
      const { w, old, start, hold, seen } = await setUp(t, onMac);
      const go = hold(name === "code" ? "/exec" : "/mcp");
      const working = call(old);
      await until("the call", () => seen.length);
      old.stop();
      const next = await start();
      go();
      await working;
      await w.pass(1300);
      assert.ok(fs.existsSync(w.artifact("blender/task-1/autosave.blend")));
      assert.ok((await work(next)).includes(SAVE));
    });

  test(`${where}: a scene that opens during the reload is not left behind, and the call says what to do`, async (t) => {
    const { w, mac, old, start, hold, seen } = await setUp(t, onMac);
    const go = hold(onMac ? "/scenes" : "/sandboxes");
    const working = work(old);
    await until("the opening", () => seen.length);
    old.stop();
    const next = await start();
    go();
    assert.match(await working, /^error: this plugin was restarted before .*call again/);
    await until("the stop", () => !(onMac ? mac.scenes : w.e2b.sandboxes).size);
    assert.ok(!fs.existsSync(w.stateFile));
    assert.match(await work(next), /job bj-1 \(live scene\): done after 1 s$/);
  });

  test(`${where}: the old copy leaves the files of the new one alone`, async (t) => {
    const { w, old, start, hold, seen } = await setUp(t, onMac);
    await work(old);
    const go = hold("/exec");
    const working = work(old);
    await until("the call", () => seen.length);
    old.stop();
    const next = await start();
    await next.call("blender_tool", { name: "get_scene_info" }, "task-2");
    const { lastUse } = w.state()[KEY];
    t.mock.timers.tick(5000);
    go();
    await working;
    assert.deepEqual(Object.keys(w.state()), [KEY, "team-a:task-2"]);
    assert.equal(w.state()[KEY].lastUse, lastUse);
    // whatever still comes in there
    await old.call("blender_stop");
    assert.deepEqual([Object.keys(w.state()), w.usage], [[KEY, "team-a:task-2"], []]);
    // the new copy closes the books
    await w.pass(20);
    await next.call("blender_push", { paths: [] });
    assert.deepEqual(w.usage.length, 1);
  });

  test(`${where}: a call that comes in late in the old copy starts nothing`, async (t) => {
    const { w, mac, old } = await setUp(t, onMac);
    await work(old);
    old.stop();
    const asked = () => [...mac.lines, ...w.e2b.requests.map((r) => `${r.method} ${r.url}`)].filter((l) => /POST .*(exec|mcp|sandboxes|scenes)$/.test(l)).length;
    const before = asked();
    for (const call of [work(old), old.call("blender_tool", { name: "import_asset" }), work(old, "print(1)", "task-2")]) assert.match(await call, /^error: this plugin was restarted before .*call again/);
    assert.equal(asked(), before);
  });

  test(`${where}: a job is announced once when a poll of the old copy ends late`, async (t) => {
    const { w, old, start, hold, seen, scene } = await setUp(t, onMac);
    await work(old, "# long");
    scene().finish("bj-1");
    const go = hold("/jobs/bj-1");
    t.mock.timers.tick(10_000);
    await until("the poll", () => seen.length);
    old.stop();
    await start();
    go();
    await sleep(20);
    assert.deepEqual(w.wakes, []); // left to the new copy
    await w.pass(20);
    assert.deepEqual([w.settled.length, w.wakes.length], [1, 1]);
  });

  test(`${where}: the old copy does not stop a scene it was saving`, async (t) => {
    const { w, mac, old, start, hold, seen } = await setUp(t, onMac, { idle_s: 500 }); // before the first save on schedule
    await work(old);
    await w.pass(390);
    const go = hold("autosave.blend");
    t.mock.timers.tick(10_000);
    await until("the save", () => seen.length);
    old.stop();
    const next = await start();
    go();
    await sleep(20);
    assert.equal((onMac ? mac.scenes : w.e2b.sandboxes).size, 1);
    assert.deepEqual(w.usage, []);
    await w.pass(40); // the new copy saves it and stops it
    assert.deepEqual([(onMac ? mac.scenes : w.e2b.sandboxes).size, w.usage.length], [0, 1]);
    assert.match(await work(next), /\(idle 500s\).*autosave\.blend/);
  });
}

const autosaves = (mac) => mac.requests.filter((r) => /"label":"autosave/.test(r.body)).length;

test("a look at a scene that ends late in the old copy starts no save there", async (t) => {
  for (const [name, end, spoil] of [
    ["the idle time is over", `/scenes/${SCENE}`, () => {}],
    ["its host wants it back", "/exec", (mac) => mac.closing.set(SCENE, "low memory")],
  ])
    await t.test(name, async (t) => {
      const { w, mac, old, start, hold, seen } = await setUp(t, true, { idle_s: 500 });
      await work(old);
      await w.pass(390);
      const go = hold(end);
      const working = end === "/exec" ? work(old) : t.mock.timers.tick(10_000);
      await until("the request", () => seen.length);
      old.stop();
      await start();
      spoil(mac);
      go();
      await working;
      await sleep(20);
      assert.equal(autosaves(mac), 0);
      await w.pass(120);
      assert.deepEqual([autosaves(mac), mac.count(`DELETE /scenes/${SCENE}`)], [1, 1]);
    });
});

test("a save that ends late in the old copy does not replace a newer one", async (t) => {
  const { w, mac, old, start, hold, seen, scene } = await setUp(t, true, { idle_s: 7200 });
  await work(old);
  await w.pass(590);
  const go = hold("autosave.blend");
  t.mock.timers.tick(10_000);
  await until("the save", () => seen.length);
  old.stop();
  const next = await start();
  mac.hold = () => {}; // only the first download is slow
  scene().blend = "newer";
  await work(next);
  const file = w.artifact("blender/task-1/autosave.blend");
  // not w.pass: it waits for the answer that is held back
  for (let i = 0; i < 65 && !fs.existsSync(file); i++) {
    t.mock.timers.tick(10_000);
    await sleep(5);
  }
  assert.equal(fs.readFileSync(file, "utf8"), "newer");
  go();
  await sleep(20);
  assert.equal(fs.readFileSync(file, "utf8"), "newer");
});

test("in the cloud: an import that fails beside live code does not cost that code its save", async (t) => {
  const { w, old } = await setUp(t, false);
  let fail;
  w.e2b.hold = (u) => u.pathname === "/mcp" && new Promise((_, reject) => (fail = reject));
  const importing = old.call("blender_tool", { name: "import_asset" });
  await until("the import", () => fail);
  await work(old);
  w.e2b.hold = null;
  fail(new Error("the connection broke"));
  assert.equal(await importing, "error: the connection broke");
  await w.pass(1100);
  assert.ok(fs.existsSync(w.artifact("blender/task-1/autosave.blend")));
});

test("no live work starts in the old copy: the new one would not know of it", async (t) => {
  const { w, mac, old, start, hold, seen } = await setUp(t);
  await work(old);
  fs.mkdirSync(w.artifact("kit"), { recursive: true });
  fs.writeFileSync(w.artifact("kit/run.py"), "print(1)");
  const go = hold("run.py");
  const working = old.call("blender_python", { script: "artifacts/kit/run.py" });
  await until("the upload", () => seen.length);
  old.stop();
  await start();
  go();
  assert.match(await working, /^error: this plugin was restarted before .*call again/);
  assert.equal(mac.lines.filter((l) => l.endsWith("/exec")).length, 1);
});

test("a job that the old copy has settled is not announced by the new one", async (t) => {
  for (const [name, tool, args] of [["blender_job", "blender_job", { job_id: "bj-1" }], ["blender_stop", "blender_stop", { save_blend: "chair" }]])
    await t.test(name, async (t) => {
      const { w, old, start, hold, seen, scene } = await setUp(t);
      await work(old, "# long", undefined);
      const job = scene().jobs.get("bj-1");
      if (tool === "blender_job") scene().finish("bj-1");
      else job.kind = "background"; // the save does not wait for it
      const go = hold(tool === "blender_job" ? "/jobs/bj-1" : "/exec");
      const calling = old.call(tool, args);
      await until("the call", () => seen.length);
      old.stop();
      await start();
      go();
      await calling;
      await w.pass(40);
      assert.deepEqual([w.settled.length, w.wakes], [1, []]);
    });
});

test("a job the old copy has just started is known to blender_job and blender_stop at once", async (t) => {
  for (const [tool, args] of [["blender_job", { job_id: "bj-1" }], ["blender_stop", {}]])
    await t.test(tool, async (t) => {
      const { w, old, start, hold, seen, scene } = await setUp(t);
      const go = hold("/exec");
      const working = work(old, "# long");
      await until("the call", () => seen.length);
      old.stop();
      const next = await start();
      go();
      await working;
      scene().finish("bj-1");
      await next.call(tool, args);
      await w.pass(40);
      assert.deepEqual([w.settled.length, w.wakes], [1, []]);
    });
});

test("a job the old copy has just started keeps its scene from being given back", async (t) => {
  const { mac, old, start, hold, seen } = await setUp(t);
  await work(old);
  const go = hold("/spawn");
  const working = old.call("blender_python", { code: "# long", background: true });
  await until("the call", () => seen.length);
  old.stop();
  const next = await start();
  go();
  await working;
  mac.closing.set(SCENE, "low memory");
  // before the first poll of the new copy
  assert.match(await work(next), /^error: this scene is being closed by its host: low memory/);
  assert.equal(mac.count(`DELETE /scenes/${SCENE}`), 0);
});

test("a job whose scene this copy does not know ends once, with a word to the agent", async (t) => {
  const { w, start, old } = await setUp(t);
  old.stop();
  await start();
  w.pendingJobs.push({ id: "track-9", workspace: "team-a", agent: "modeler", taskId: "task-1", sessionKey: "s", externalId: `${SECOND}:bj-7`, label: "blender: bake.py" });
  w.pendingJobs.push({ id: "track-10", workspace: "team-a", agent: "modeler", externalId: "x:y", label: "another plugin's" });
  await w.pass(40);
  assert.deepEqual(w.settled.map((s) => [s.id, s.status]), [["track-9", "failed"]]);
  assert.equal(w.wakes.length, 1);
  assert.match(w.wakes[0].prompt, /bj-7 \(bake\.py\) FAILED.*nothing to fix in the script/s);
});

// -- why a scene ended, over a restart ---------------------------------------

/** A scene on a Mac that was saved and then closed, while nobody called. */
async function lost(t) {
  const s = await setUp(t);
  await work(s.old);
  await s.w.pass(620);
  s.mac.shut(SCENE, "low memory");
  await s.w.pass(20);
  assert.deepEqual(s.w.state(), {});
  s.old.stop();
  return s;
}

test("after a restart the next call still says why the scene ended and where its save is, once", async (t) => {
  const { w, start } = await lost(t);
  const next = await start();
  assert.match(await next.call("blender_job"), /\[The previous sandbox stopped \(closed by its host: low memory\)\. Its last save: artifacts\/blender\/task-1\/autosave\.blend\]$/);
  next.stop();
  const later = await start();
  assert.match(await work(later), /^\[A NEW sandbox was started: .*\(closed by its host: low memory\).*autosave\.blend/);
  await later.call("blender_stop");
  later.stop();
  const last = await start();
  assert.equal(await last.call("blender_job"), "no sandbox for this task (it starts on the first blender_* call)");
  assert.ok(!/key-of-|e2b-key/.test(fs.readFileSync(endedFile(w), "utf8")));
});

test("a job of a scene that ended before the restart: the reason of its Mac", async (t) => {
  const { w, start } = await lost(t);
  await start();
  w.pendingJobs.push({ id: "track-9", workspace: "team-a", agent: "modeler", taskId: "task-1", sessionKey: "s", externalId: `${SCENE}:bj-7`, label: "blender: bake.py" });
  await w.pass(10);
  assert.match(w.settled[0].error, /\(closed by its host: low memory\)/);
});

test("why a scene ended is forgotten after a day", async (t) => {
  const { start } = await lost(t);
  t.mock.timers.tick((DAY + 60) * 1000);
  assert.doesNotMatch(await work(await start()), /NEW sandbox/);
});

test("a save that arrives when its scene has ended is known after a restart, too", async (t) => {
  const { w, mac, old, start, hold, seen } = await setUp(t);
  await work(old);
  await w.pass(590);
  const go = hold("autosave.blend");
  t.mock.timers.tick(10_000);
  await until("the save", () => seen.length);
  mac.shut(SCENE, "low memory");
  t.mock.timers.tick(20_000);
  await until("the end of the scene", () => !w.state()[KEY]);
  go();
  await until("the file", () => w.logs.some((l) => l.includes("scene saved to")));
  old.stop();
  assert.ok((await work(await start())).includes(SAVE));
});

test("a save that ends late in the old copy leaves ended.json to the new one", async (t) => {
  const { w, mac, old, start, hold, seen } = await setUp(t);
  await work(old);
  await w.pass(590);
  const go = hold("autosave.blend");
  t.mock.timers.tick(10_000);
  await until("the save", () => seen.length);
  mac.shut(SCENE, "low memory");
  t.mock.timers.tick(20_000);
  await until("the end of the scene", () => !w.state()[KEY]);
  old.stop();
  const next = await start();
  assert.match(await work(next), /NEW sandbox/); // told: the entry is used up
  assert.equal(fs.readFileSync(endedFile(w), "utf8"), "{}");
  go();
  await until("the file", () => w.logs.some((l) => l.includes("scene saved to")));
  assert.equal(fs.readFileSync(endedFile(w), "utf8"), "{}");
});

test("a file of ended scenes that is missing, damaged or strange stops nothing", async (t) => {
  for (const text of [null, "", "{", "null", "[]", "5", `{"${KEY}": null}`, `{"${KEY}": {"at": "x"}}`, `{"${KEY}": {"reason": "gone", "at": ${Date.UTC(2026, 0, 1)}}}`, `{"${KEY}": {"reason": 1, "at": 5, "saved": {}}}`, `{"${KEY}": {"reason": "gone", "at": ${Date.UTC(2026, 0, 1)}, "saved": 7, "savedAt": "x", "saveNote": 5}}`])
    await t.test(String(text), async (t) => {
      const { w, start } = await lost(t);
      if (text === null) fs.rmSync(endedFile(w));
      else fs.writeFileSync(endedFile(w), text);
      const next = await start();
      assert.match(await next.call("blender_job"), /^no sandbox for this task/);
      assert.match(await work(next), /job bj-1 \(live scene\): done after 1 s$/);
    });
});

test("a file of ended scenes that cannot be written stops nothing", async (t) => {
  const { w, mac, old } = await setUp(t);
  await work(old);
  fs.mkdirSync(endedFile(w));
  mac.shut(SCENE, "low memory");
  assert.match(await work(old), /^\[A NEW sandbox was started: .*low memory/);
});

test("sandboxes.json holds scenes and nothing else: version 0.2.7 reads every entry as one", async (t) => {
  const { w, mac, start } = await lost(t);
  const next = await start();
  await work(next, "print(1)", "task-2");
  assert.deepEqual(Object.values(w.state()).map((b) => b.id), [...mac.scenes.keys()]);
});

test("without Macs: after a restart no word about the last sandbox, as in 0.4.0", async (t) => {
  const { w, old, start } = await setUp(t, false);
  await work(old);
  await w.pass(1300);
  assert.deepEqual(w.state(), {});
  old.stop();
  assert.equal(await work(await start()), "job bj-1 (live scene): done after 1 s");
  assert.ok(!fs.existsSync(endedFile(w)));
});
