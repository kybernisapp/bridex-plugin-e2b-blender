import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import test from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { createMac, Gone, Unreachable } from "../backends.mjs";
import { until, world } from "./fakes.mjs";

const SCENE = "mac-000000000001";
const SECOND = "mac-000000000002";
const KEY = "team-a:task-1";
const SAVE = "artifacts/blender/task-1/autosave.blend";
const NO_ANSWER = "error: the Mac running this scene does not answer — try again in a minute";
const never = new Promise(() => {});

/** A Mac with one scene, opened by a call that built something. */
async function opened(t, config = {}, code = "print(1)") {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config], ...config });
  await plugin.call("blender_python", { code });
  return { w, mac, plugin, scene: mac.scenes.get(SCENE), work: (c = "print(2)") => plugin.call("blender_python", { code: c }) };
}

/** The saves the plugin asked for by itself, and the downloads of them. */
const saves = (mac) => mac.requests.filter((r) => r.path.endsWith("/api/exec") && /"label":"autosave/.test(r.body)).length;
const downloads = (mac) => mac.requests.filter((r) => r.method === "GET" && r.path.endsWith("autosave.blend")).length;
const deletes = (mac, id = SCENE) => mac.count(`DELETE /scenes/${id}`);
const touches = (mac, id = SCENE) => mac.count(`POST /scenes/${id}/timeout`);
const file = (w) => fs.readFileSync(w.artifact("blender/task-1/autosave.blend"), "utf8");

/** Moves the clock like w.pass, which waits for the answers: for tests that hold one back. */
const tick = async (t, seconds) => {
  for (let i = 0; i < seconds; i += 10) {
    t.mock.timers.tick(10_000);
    await sleep(10);
  }
};

/** A promise and the way to end it. */
const gate = () => {
  let open;
  const shut = new Promise((done) => (open = done));
  return { shut, open };
};

// -- saves on schedule ------------------------------------------------------

test("a changed scene is saved every 600 s, an unchanged one is not", async (t) => {
  const { w, mac, scene, work } = await opened(t, { idle_s: 7200 });
  const before = touches(mac);
  const { lastUse, expiresAt } = w.state()[KEY];
  await w.pass(580);
  assert.equal(saves(mac), 0);
  await w.pass(40);
  assert.deepEqual([saves(mac), downloads(mac), file(w)], [1, 1, "blend"]);
  // it is no use of the scene: the timers stay, nobody is woken
  assert.equal(touches(mac), before);
  assert.deepEqual([w.state()[KEY].lastUse, w.state()[KEY].expiresAt], [lastUse, expiresAt]);
  assert.deepEqual([w.wakes, w.settled], [[], []]);
  assert.equal(w.state()[KEY].savedRel, SAVE);

  await w.pass(1300);
  assert.equal(saves(mac), 1);
  scene.blend = "blend 2";
  await work();
  await w.pass(20);
  assert.deepEqual([saves(mac), file(w)], [2, "blend 2"]);
});

test("a change during a save is not in it: it is saved next time", async (t) => {
  const { w, mac, scene, work } = await opened(t, { idle_s: 7200 });
  await w.pass(590);
  const slow = gate();
  mac.hold = (req) => req.url.endsWith("autosave.blend") && slow.shut;
  await tick(t, 10);
  assert.equal(downloads(mac), 1);
  await tick(t, 10);
  scene.blend = "blend 2";
  await work();
  await tick(t, 10);
  slow.open();
  await until("the first save", () => w.state()[KEY].savedRel);
  await w.pass(620);
  assert.deepEqual([saves(mac), file(w)], [2, "blend 2"]);
});

test("background jobs do not make a scene worth saving", async (t) => {
  const { w, mac, plugin } = await opened(t, { idle_s: 7200 });
  await w.pass(620);
  await plugin.call("blender_python", { code: "print(1)", background: true });
  await w.pass(1300);
  assert.equal(saves(mac), 1);
});

test("a save on schedule waits for live code, a job and a call of the agent", async (t) => {
  for (const [name, args] of [["live code", { code: "# long" }], ["a background job", { code: "# long", background: true }]])
    await t.test(name, async (t) => {
      const { w, mac, plugin, scene } = await opened(t);
      await plugin.call("blender_python", args);
      await w.pass(700);
      assert.equal(saves(mac), 0);
      scene.finish("bj-2");
      await w.pass(40);
      assert.equal(saves(mac), 1);
    });
  await t.test("a call", async (t) => {
    const { w, mac, plugin } = await opened(t);
    await w.pass(590);
    // a preview has its own camera and materials in the scene until it is over
    const shot = gate();
    mac.hold = (req) => req.url.endsWith("/screenshot") && shot.shut;
    const looking = plugin.call("blender_preview", { views: ["front"] });
    await until("the screenshot", () => mac.lines.some((l) => l.endsWith("/screenshot")));
    const looks = mac.count(`GET /scenes/${SCENE}`);
    await tick(t, 40);
    assert.equal(mac.count(`GET /scenes/${SCENE}`), looks + 2);
    assert.equal(saves(mac), 0);
    shot.open();
    await looking;
    await w.pass(20);
    assert.equal(saves(mac), 1);
  });
});

test("a scene over 200 MB is copied only before it closes", async (t) => {
  const { w, mac, scene } = await opened(t);
  scene.blendMB = 201;
  await w.pass(1000);
  assert.deepEqual([saves(mac), downloads(mac)], [1, 0]);
  await w.pass(120); // idle
  assert.deepEqual([saves(mac), downloads(mac), deletes(mac)], [2, 1, 1]);
  assert.equal(file(w), "blend");
});

test("a save that failed is logged and tried again after the interval", async (t) => {
  const { w, mac, scene } = await opened(t, { idle_s: 7200 });
  scene.broken = "RuntimeError: no space left";
  await w.pass(1180);
  assert.equal(saves(mac), 1);
  assert.equal(w.logs.filter((l) => l.startsWith("warn") && l.includes("no space left")).length, 1);
  scene.broken = null;
  await w.pass(40);
  assert.deepEqual([saves(mac), file(w)], [2, "blend"]);
});

test("a scene without work of the agent does not replace the last save", async (t) => {
  const { w, mac, scene, plugin, work } = await opened(t);
  await w.pass(620);
  assert.equal(file(w), "blend");
  mac.shut(SCENE, "low memory");
  assert.ok((await work()).includes(SAVE));
  mac.scenes.get(SECOND).empty = true;
  await w.pass(700);
  assert.deepEqual([saves(mac), scene.saves], [2, 1]);
  assert.equal(file(w), "blend");
  // and the way to it is not forgotten when this scene ends too
  mac.shut(SECOND, "low memory");
  assert.ok((await plugin.call("blender_python", { code: "print(1)" })).includes(SAVE));
});

test("saves on schedule go one at a time, a last save waits for none of them", async (t) => {
  const { w, mac, plugin } = await opened(t, { idle_s: 7200 });
  for (const task of ["task-2", "task-3"]) await plugin.call("blender_python", { code: "print(1)" }, task);
  await w.pass(590);
  const slow = gate();
  mac.hold = (req) => req.url.startsWith(`/scenes/${SCENE}/`) && req.url.endsWith("autosave.blend") && slow.shut;
  await tick(t, 40);
  assert.deepEqual([saves(mac), downloads(mac)], [1, 1]);
  mac.closing.set(SECOND, "low memory");
  await tick(t, 20);
  await until("the last save", () => deletes(mac, SECOND));
  assert.deepEqual([saves(mac), downloads(mac)], [2, 2]);
  // the third one is in use when its turn comes: a preview has its own camera and materials in the scene
  const shot = gate();
  const first = mac.hold;
  mac.hold = (req) => (req.url.endsWith("/screenshot") ? shot.shut : first(req));
  const looking = plugin.call("blender_preview", { views: ["front"] }, "task-3");
  await until("the screenshot", () => mac.lines.some((l) => l.endsWith("/screenshot")));
  slow.open();
  await tick(t, 40);
  assert.deepEqual([saves(mac), downloads(mac)], [2, 2]);
  shot.open();
  await looking;
  await w.pass(20);
  assert.deepEqual([saves(mac), downloads(mac)], [3, 3]);
  await w.pass(100);
  assert.equal(saves(mac), 3);
});

test("in the cloud nothing is saved on schedule", async (t) => {
  const w = world(t);
  const plugin = await w.plugin({ idle_s: 3000 });
  await plugin.call("blender_python", { code: "print(1)" });
  w.e2b.requests.length = 0;
  await w.pass(2800);
  assert.deepEqual(w.e2b.requests, []);
  assert.deepEqual(Object.keys(w.state()[KEY]).filter((k) => /At$|^saved|^unreach/.test(k)), ["createdAt", "expiresAt"]);
});

// -- a Mac that does not answer ---------------------------------------------

test("a Mac silent for 30 s: the call says so, the scene stays", async (t) => {
  const { w, mac, work } = await opened(t);
  w.hurry = true;
  mac.mode = "silent";
  assert.equal(await work(), NO_ANSWER);
  await w.pass(30);
  assert.equal(await work(), NO_ANSWER);
  mac.mode = "up";
  assert.match(await work(), /^job bj-2/);
  assert.equal(w.state()[KEY].id, SCENE);
  assert.ok(!("unreachableSince" in w.state()[KEY]));
});

test("a Mac silent for a minute: the scene is lost, its jobs end, the next call opens another", async (t) => {
  const { w, mac, plugin, work } = await opened(t);
  await w.pass(620);
  await plugin.call("blender_python", { code: "# long", background: true });
  mac.mode = "reset";
  assert.equal(await work(), NO_ANSWER);
  await w.pass(50);
  assert.equal(w.state()[KEY].id, SCENE);
  assert.deepEqual(w.settled, []);
  await w.pass(30);
  assert.deepEqual(w.state(), {});
  assert.deepEqual(w.settled.map((s) => s.status), ["failed"]);
  assert.match(w.settled[0].error, /\(the Mac running this scene does not answer\)/);
  assert.equal(w.wakes.length, 1);
  assert.match(w.wakes[0].prompt, /the Mac running this scene does not answer.*nothing to fix in the script/s);
  const answer = await work();
  assert.match(answer, /^\[A NEW sandbox was started: .*\(the Mac running this scene does not answer\)/);
  assert.ok(answer.includes(SAVE));
  assert.equal(w.e2b.started, 1);
  assert.ok(!(await work()).includes("NEW sandbox")); // said once
  assert.deepEqual(w.usage.map((u) => u.kind), ["mac:blender"]);
  assert.ok(!w.logs.join().includes(mac.token));
});

test("the call that finds the minute over opens the next scene itself", async (t) => {
  const { w, mac, work } = await opened(t);
  await w.pass(10);
  mac.mode = "reset";
  assert.equal(await work(), NO_ANSWER); // at 10 s, the watcher looks at 20, 40 and 60 s
  await w.pass(59);
  assert.equal(await work(), NO_ANSWER);
  await w.pass(1);
  assert.match(await work(), /\(the Mac running this scene does not answer\)/);
  assert.equal(w.e2b.started, 1);
});

for (const [back, kept] of [[40, true], [59, true], [61, false]])
  test(`a Mac that is back after ${back} s ${kept ? "keeps" : "has lost"} the scene`, async (t) => {
    const { w, mac, work } = await opened(t);
    mac.mode = "reset";
    await work();
    await w.pass(back);
    mac.mode = "up";
    await w.pass(20);
    assert.equal(Boolean(w.state()[KEY]), kept);
    if (!kept) return;
    // the next silence is counted from its own beginning
    mac.mode = "reset";
    await w.pass(50);
    assert.equal(w.state()[KEY].id, SCENE);
    mac.mode = "up";
    assert.match(await work(), /^job bj-2/);
  });

test("time in which the plugin itself stood still is no silence of the Mac", async (t) => {
  const { w, mac, work } = await opened(t, { idle_s: 7200 });
  mac.mode = "reset";
  assert.equal(await work(), NO_ANSWER);
  // the machine of the instance sleeps for an hour: the next answer comes after it
  t.mock.timers.tick(3600_000);
  await sleep(30);
  assert.equal(w.state()[KEY]?.id, SCENE);
  await w.pass(50);
  assert.equal(w.state()[KEY]?.id, SCENE);
  await w.pass(20);
  assert.deepEqual(w.state(), {});
});

test("scenes on one Mac are counted one by one", async (t) => {
  const { w, mac, plugin } = await opened(t, { idle_s: 7200 });
  await plugin.call("blender_python", { code: "print(1)" }, "task-2");
  w.hurry = true;
  mac.hold = (req) => req.url.includes(SCENE) && never;
  await w.pass(100);
  assert.deepEqual(Object.values(w.state()).map((b) => b.id), [SECOND]);
});

test("after a restart an old silence is not held against a scene", async (t) => {
  const { w, mac, plugin } = await opened(t, { idle_s: 7200 });
  mac.mode = "reset";
  await plugin.call("blender_python", { code: "print(1)" });
  assert.ok(w.state()[KEY].unreachableSince);
  plugin.stop();
  t.mock.timers.tick(3600_000);

  await w.plugin({ mac_hosts: [mac.config], idle_s: 7200 });
  await w.pass(70);
  assert.equal(w.state()[KEY].id, SCENE);
  await w.pass(20);
  assert.deepEqual(w.state(), {});
});

test("a Mac that vanishes in the middle of a call does not hold it for long, nor a second time", async (t) => {
  for (const [name, args, held, limit] of [
    ["blender_python", { code: "print(2)" }, "/exec", 165],
    ["blender_python", { code: "print(2)", background: true }, "/spawn", 165],
    ["blender_preview", { views: ["front"] }, "/screenshot", 195],
    ["blender_tool", { name: "get_scene_info" }, "/mcp", 195],
    ["blender_job", { job_id: "bj-1" }, "/jobs/bj-1", 15],
    ["blender_pull", { paths: ["/work/in"] }, "/ls?path=%2Fwork%2Fin", 15],
    ["blender_pull", { paths: ["/work/a.png"] }, "/files?path=%2Fwork%2Fa.png", 30],
    ["blender_push", { paths: ["artifacts/a.bin"] }, "/files?path=%2Fwork%2Fin%2Fa.bin", 25],
  ])
    await t.test(`${name} at ${held}`, async (t) => {
      const { w, mac, plugin } = await opened(t);
      fs.mkdirSync(w.artifact(""), { recursive: true });
      fs.writeFileSync(w.artifact("a.bin"), Buffer.alloc(1_000_000)); // 10 s at the slowest line
      w.hurry = true;
      const from = mac.requests.length;
      let gone = false;
      mac.hold = (req) => (gone ||= req.url.endsWith(held)) && never;
      assert.equal(await plugin.call(name, args), NO_ANSWER);
      const asked = mac.lines.slice(from);
      assert.equal(asked.filter((l) => l.endsWith("/timeout")).length, /pull|job/.test(name) ? 0 : 1);
      assert.ok(w.logs.some((l) => l.startsWith("warn") && l.endsWith(`(no answer in ${limit} s)`)), w.logs.join("\n"));
    });
});

test("the first MCP call waits for a busy Blender: its Mac is not silent", async (t) => {
  const { w, mac, plugin } = await opened(t);
  w.hurry = true;
  // the session starts with a question to Blender, which waits for the code that runs there
  mac.hold = (req) => req.url.endsWith("/mcp") && sleep(39);
  assert.equal(await plugin.call("blender_tool", { name: "get_scene_info" }), "ran get_scene_info");
  assert.ok(!("unreachableSince" in w.state()[KEY]));
});

test("a preview whose Mac vanished does not wait for the camera to be put back", async (t) => {
  const { mac, plugin } = await opened(t);
  let gone = false;
  mac.hold = (req) => {
    if (req.url.endsWith("/screenshot")) {
      gone = true;
      req.socket.destroy();
    }
    return gone && never;
  };
  assert.equal(await Promise.race([plugin.call("blender_preview", { views: ["front"] }), sleep(1000)]), NO_ANSWER);
  await until("the request to put it back", () => mac.requests.at(-1).body.includes("preview camera: restore"));
});

test("an idle scene is not closed unsaved because its Mac was silent for a moment", async (t) => {
  const { w, mac } = await opened(t, { idle_s: 300 });
  let broken = 0;
  mac.hold = (req) => {
    if (req.url.endsWith("/exec") && !broken++) req.socket.destroy();
  };
  await w.pass(200);
  assert.deepEqual([broken, deletes(mac)], [1, 0]);
  await w.pass(20);
  assert.deepEqual([downloads(mac), deletes(mac), file(w)], [1, 1, "blend"]);
});

test("an idle scene is not closed before its last save is there", async (t) => {
  for (const [name, spoil, mend] of [
    ["code still runs", (s) => s.jobs.set("live", { id: "live", kind: "live", status: "running" }), (s) => s.finish("live")],
    ["the save fails", (s) => (s.broken = "RuntimeError: no space left"), (s) => (s.broken = null)],
  ])
    await t.test(name, async (t) => {
      const { w, mac, scene } = await opened(t, { idle_s: 300 });
      spoil(scene);
      await w.pass(200);
      assert.deepEqual([saves(mac), deletes(mac)], [1, 0]);
      mend(scene);
      await w.pass(20);
      assert.deepEqual([downloads(mac), deletes(mac), file(w)], [1, 1, "blend"]);
    });
  await t.test("not for ever", async (t) => {
    const { w, mac, scene, work } = await opened(t, { idle_s: 300 });
    scene.broken = "RuntimeError: no space left";
    await w.pass(340);
    assert.deepEqual([w.state(), deletes(mac)], [{}, 1]);
    assert.match(await work(), /\(idle 300s\).*redo the setup/);
  });
});

test("blender_stop does not throw away a scene it could not save because its Mac was silent", async (t) => {
  const { w, mac, plugin, work } = await opened(t);
  mac.mode = "reset";
  assert.equal(await plugin.call("blender_stop", { save_blend: "tower" }), NO_ANSWER);
  mac.mode = "up";
  assert.match(await work(), /^job bj-2/);
  assert.match(await plugin.call("blender_stop", { save_blend: "tower" }), /^saved scene: /);
  assert.deepEqual([w.state(), deletes(mac)], [{}, 1]);
});

test("a silent Mac does not cost a cloud scene its save", async (t) => {
  const { w, mac, plugin } = await opened(t);
  mac.full = "no room";
  await plugin.call("blender_python", { code: "print(1)" }, "task-2");
  assert.equal(w.e2b.started, 1);
  const answer = gate();
  mac.hold = () => answer.shut;
  const passing = w.pass(1100); // the first look at the Mac hangs, the clock with it
  await until("the look at the Mac", () => mac.lines.at(-1) === `GET /scenes/${SCENE}`);
  const looks = mac.requests.length;
  t.mock.timers.tick(1080_000);
  await until("the end of the cloud scene", () => w.e2b.requests.some((r) => r.method === "DELETE"));
  assert.ok(w.e2b.requests.some((r) => r.url.endsWith("autosave.blend")));
  await sleep(30);
  assert.equal(mac.requests.length, looks); // one look at a scene at a time
  mac.hold = () => {};
  answer.open();
  await passing;
});

// -- a host that wants the place back ---------------------------------------

test("closing: the scene is saved and given back, the next call says why", async (t) => {
  const { w, mac, work } = await opened(t);
  mac.closing.set(SCENE, "low memory");
  await w.pass(40);
  assert.deepEqual([saves(mac), downloads(mac), deletes(mac)], [1, 1, 1]);
  const answer = await work();
  assert.match(answer, /^\[A NEW sandbox was started: .*\(closed by its host: low memory\)/);
  assert.ok(answer.includes(SAVE));
  assert.ok(!(await work()).includes("low memory"));
});

test("closing while a background job runs: the scene is saved and stays for the job", async (t) => {
  for (const [name, ends] of [["until it ends", true], ["until the host closes it", false]])
    await t.test(name, async (t) => {
      const { w, mac, plugin, scene, work } = await opened(t);
      await plugin.call("blender_python", { code: "# long", background: true });
      mac.closing.set(SCENE, "low memory");
      await w.pass(60);
      assert.deepEqual([saves(mac), downloads(mac), deletes(mac), w.settled], [1, 1, 0, []]);
      assert.match(await work(), /^error: .*closed by its host: low memory/); // no new work in it
      assert.equal(deletes(mac), 0);
      if (ends) scene.finish("bj-2");
      else mac.shut(SCENE, "low memory");
      await w.pass(20);
      assert.deepEqual([deletes(mac), w.settled.map((s) => s.status), w.wakes.length], ends ? [1, ["succeeded"], 1] : [0, ["failed"], 1]);
      if (ends) {
        assert.match(w.wakes[0].prompt, /this scene is being closed by its host: low memory/);
        assert.doesNotMatch(w.wakes[0].prompt, /stays up/);
      } else assert.match(w.settled[0].error, /closed by its host: low memory/);
      assert.match(await work(), /\(closed by its host: low memory\).*autosave\.blend/);
    });
});

test("closing learned by a call: it goes on in the next scene and says why", async (t) => {
  const { w, mac, work } = await opened(t);
  mac.closing.set(SCENE, "low memory");
  const answers = await Promise.all([work(), work(), w.pass(20)]);
  assert.equal(answers.filter((a) => /\(closed by its host: low memory\).*autosave\.blend/.test(a ?? "")).length, 1);
  assert.deepEqual([saves(mac), deletes(mac), mac.count("POST /scenes")], [1, 1, 2]);
  assert.equal(mac.scenes.get(SECOND).jobs.size, 2);
});

test("closing while a call runs: the call ends first, then one save and one DELETE", async (t) => {
  const { w, mac, scene, work } = await opened(t);
  const code = gate();
  mac.hold = (req) => req.url.endsWith("/exec") && code.shut;
  const working = work();
  await until("the call", () => scene.jobs.size === 2);
  mac.closing.set(SCENE, "low memory");
  await tick(t, 40);
  assert.equal(mac.count(`GET /scenes/${SCENE}`), 2);
  assert.deepEqual([saves(mac), deletes(mac)], [0, 0]);
  scene.blend = "with the last call";
  mac.hold = () => {};
  code.open();
  assert.match(await working, /^job bj-2/);
  await until("the end", () => deletes(mac));
  await w.pass(20);
  assert.deepEqual([saves(mac), deletes(mac), file(w)], [1, 1, "with the last call"]);
});

test("closing while a file is on its way: the scene waits for it", async (t) => {
  const { w, mac, scene, plugin } = await opened(t);
  scene.files.set("/work/a.png", Buffer.from("png"));
  const slow = gate();
  mac.hold = (req) => req.url.endsWith("a.png") && slow.shut;
  const pulling = plugin.call("blender_pull", { paths: ["/work/a.png"] });
  await until("the file", () => mac.lines.some((l) => l.endsWith("a.png")));
  mac.closing.set(SCENE, "low memory");
  await tick(t, 40);
  assert.deepEqual([downloads(mac), deletes(mac)], [1, 0]);
  slow.open();
  assert.match(await pulling, /^pulled 1 file/);
  await until("the end", () => deletes(mac));
  assert.deepEqual([saves(mac), deletes(mac)], [1, 1]);
});

test("closing: a save that fails is tried once at every look", async (t) => {
  const { w, mac, scene } = await opened(t);
  scene.broken = "RuntimeError: no space left";
  mac.closing.set(SCENE, "low memory");
  await w.pass(40);
  assert.deepEqual([saves(mac), deletes(mac)], [2, 0]);
  scene.broken = null;
  await w.pass(20);
  assert.deepEqual([saves(mac), deletes(mac), file(w)], [3, 1, "blend"]);
});

test("closing during a preview: the views that are left would use up the time for the save", async (t) => {
  const { w, mac, plugin } = await opened(t);
  fs.mkdirSync(w.artifact(""), { recursive: true });
  fs.writeFileSync(w.artifact("sheet.png"), "sheet");
  const shot = gate();
  mac.hold = (req) => req.url.endsWith("/screenshot") && shot.shut;
  const looking = plugin.call("blender_preview", { views: ["front", "right", "top"], reference: { image: "artifacts/sheet.png", height_m: 1 } });
  await until("the first picture", () => mac.lines.some((l) => l.endsWith("/screenshot")));
  mac.closing.set(SCENE, "low memory");
  await tick(t, 20);
  shot.open();
  const answer = await looking;
  assert.match(answer, /^<image>\nfront: artifacts\//);
  assert.match(answer, /^right, top, reference front: left out — this scene is being closed by its host: low memory$/m);
  assert.equal(mac.lines.filter((l) => l.endsWith("/screenshot")).length, 1);
  await until("the end", () => deletes(mac));
  assert.equal(saves(mac), 1);
});

test("closing while live code runs: the save waits for it, a scene that is not saved is not deleted", async (t) => {
  const { w, mac, scene, work } = await opened(t);
  await work("# long");
  mac.closing.set(SCENE, "low memory");
  await w.pass(60);
  assert.deepEqual([saves(mac), deletes(mac)], [1, 0]); // one save waits in Blender, not one more each time
  assert.match(await work(), /^error: .*closed by its host: low memory/);
  scene.blend = "after the code";
  scene.finish("bj-2");
  await w.pass(40);
  assert.deepEqual([saves(mac), scene.saves, deletes(mac), file(w)], [1, 1, 1, "after the code"]);
  assert.match(await work(), /\(closed by its host: low memory\).*autosave\.blend/);
});

test("closing while live code runs to the end: the last save on schedule remains", async (t) => {
  const { w, mac, work } = await opened(t);
  await w.pass(620);
  await work("# long");
  mac.closing.set(SCENE, "low memory");
  await w.pass(100);
  assert.equal(deletes(mac), 0);
  mac.shut(SCENE, "low memory");
  await w.pass(20);
  assert.match(await work(), /\(closed by its host: low memory\).*autosave\.blend/);
  assert.deepEqual([deletes(mac), w.settled.length], [0, 1]);
});

test("closing a scene without work of the agent: nothing to save", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_tool", { name: "get_scene_info" });
  mac.closing.set(SCENE, "isolation failed");
  await w.pass(20);
  assert.deepEqual([saves(mac), deletes(mac)], [0, 1]);
  assert.match(await plugin.call("blender_python", { code: "print(1)" }), /\(closed by its host: isolation failed\).*redo the setup/);
});

test("a scene its host has closed: the reason and the last save", async (t) => {
  const { w, mac, work } = await opened(t);
  await w.pass(620);
  mac.shut(SCENE, "the scene took more than 16 GB");
  assert.match(await work(), /\(closed by its host: the scene took more than 16 GB\).*autosave\.blend/);
  // in the middle of a call
  let calls = 0;
  mac.hold = (req) => void (req.url.endsWith("/timeout") && !calls++ && mac.shut(SECOND, "low memory"));
  assert.match(await work(), /^error: .*closed by its host: low memory/);
  assert.match(await work(), /\(closed by its host: low memory\)/);
});

test("a save that arrives after its scene is gone", async (t) => {
  for (const [name, kept] of [["closed by its host: it is the last save", true], ["stopped by the agent: nobody wants it", false]])
    await t.test(name, async (t) => {
      const { w, mac, plugin, work } = await opened(t);
      await w.pass(590);
      const slow = gate();
      mac.hold = (req) => req.url.endsWith("autosave.blend") && slow.shut;
      const passing = w.pass(10);
      await until("the save", () => downloads(mac));
      if (kept) {
        mac.shut(SCENE, "low memory");
        await tick(t, 20);
        assert.deepEqual(w.state(), {});
      } else await plugin.call("blender_stop");
      slow.open();
      await passing;
      assert.equal(fs.existsSync(w.artifact("blender/task-1/autosave.blend")), kept);
      assert.equal((await work()).includes(SAVE), kept);
    });
});

test("the call that learns of the closing does not wait until the Mac has stopped the scene", async (t) => {
  const { mac, work } = await opened(t);
  mac.closing.set(SCENE, "low memory");
  const stopped = gate();
  mac.hold = (req) => req.method === "DELETE" && stopped.shut;
  assert.match(await work(), /\(closed by its host: low memory\)/);
  assert.equal(deletes(mac), 1);
  stopped.open();
});

test("a host that was started again has no scenes: the last save remains", async (t) => {
  const { w, mac, work } = await opened(t);
  await w.pass(620);
  mac.scenes.clear();
  assert.match(await work(), /\(gone\).*autosave\.blend/);
});

test("the longest life ends while live code runs: an older save does not stand for the last one", async (t) => {
  const { w, mac, scene, work } = await opened(t, { idle_s: 7200, mac_max_life_s: 1200 });
  await w.pass(620);
  scene.blend = "after the code";
  await work("# long");
  await w.pass(500);
  assert.deepEqual([saves(mac), downloads(mac)], [2, 1]);
  scene.finish(scene.jobs.keys().toArray().find((id) => scene.jobs.get(id).status === "running"));
  await w.pass(100);
  assert.deepEqual([file(w), deletes(mac)], ["after the code", 1]);
});

test("a state file that cannot be written does not bring the instance down", async (t) => {
  const { w, mac, work } = await opened(t);
  const failed = [];
  const note = (e) => failed.push(e);
  process.on("unhandledRejection", note);
  t.after(() => process.off("unhandledRejection", note));
  const real = fs.writeFileSync;
  t.mock.method(fs, "writeFileSync", (f, ...rest) => {
    if (String(f) === w.stateFile) throw new Error("ENOSPC: no space left on device");
    return real(f, ...rest);
  });
  await w.pass(620);
  mac.closing.set(SCENE, "low memory");
  await w.pass(20);
  await work();
  await sleep(20);
  assert.deepEqual(failed, []);
});

test("every next call says why the scene on a Mac ended, and does not use the notice up", async (t) => {
  const calls = [
    ["blender_pull", { paths: ["/work/a.png"] }, "error: no sandbox for this task — nothing to pull"],
    ["blender_job", {}, "no sandbox for this task (it starts on the first blender_* call)"],
    ["blender_stop", {}, "no sandbox running for this task"],
  ];
  await t.test("on a Mac", async (t) => {
    const { w, mac, plugin, work } = await opened(t);
    await w.pass(620);
    mac.shut(SCENE, "low memory");
    await w.pass(20);
    await w.pass(120);
    for (const [name, args, old] of [...calls, ...calls])
      assert.equal(await plugin.call(name, args), `${old}\n[The previous sandbox stopped 2 min ago (closed by its host: low memory). Its last save: ${SAVE}]`);
    const answer = await work();
    assert.match(answer, /^\[A NEW sandbox was started: .*\(closed by its host: low memory\)/);
    // stopped by the agent itself: nothing to explain
    await plugin.call("blender_stop");
    for (const [name, args, old] of calls) assert.equal(await plugin.call(name, args), old);
  });
  await t.test("on a Mac, without a save", async (t) => {
    const { w, mac, plugin } = await opened(t);
    mac.shut(SCENE, "low memory");
    await w.pass(20);
    assert.match(await plugin.call("blender_job"), /\n\[The previous sandbox stopped \(closed by its host: low memory\)\. There is no save of it\]$/);
  });
  await t.test("in the cloud: the texts of 0.4.0", async (t) => {
    const w = world(t);
    const plugin = await w.plugin();
    await plugin.call("blender_python", { code: "print(1)" });
    await w.pass(1300);
    assert.deepEqual(w.state(), {});
    for (const [name, args, old] of calls) assert.equal(await plugin.call(name, args), old);
  });
});

// -- jobs -------------------------------------------------------------------

test("a job is settled once", async (t) => {
  for (const [name, stopped] of [["when polls overlap", false], ["when blender_stop is faster than a poll", true]])
    await t.test(name, async (t) => {
      const { w, mac, plugin, scene } = await opened(t);
      await plugin.call("blender_python", { code: "# long", background: true });
      scene.finish("bj-2");
      const answer = gate();
      mac.hold = (req) => req.url.endsWith("/jobs/bj-2") && answer.shut;
      const passing = w.pass(10);
      await until("the poll", () => mac.lines.some((l) => l.endsWith("/jobs/bj-2")));
      await tick(t, 20);
      assert.equal(mac.lines.filter((l) => l.endsWith("/jobs/bj-2")).length, 1); // a silent Mac does not collect them
      if (stopped) await plugin.call("blender_stop");
      answer.open();
      await passing;
      await w.pass(30);
      assert.equal(w.settled.length, 1);
      assert.equal(w.wakes.length, stopped ? 0 : 1);
    });
});

// -- opening ----------------------------------------------------------------

test("the log says why an earlier Mac did not take the scene", async (t) => {
  const w = world(t);
  const [one, two] = [await w.host("mac-1"), await w.host("mac-2")];
  one.full = "6 of 6 scenes are open";
  const plugin = await w.plugin({ mac_hosts: [one.config, two.config] });
  await plugin.call("blender_python", { code: "print(1)" });
  assert.ok(w.logs.some((l) => l.includes("mac-2") && l.includes("mac-1: 6 of 6 scenes are open")), w.logs.join("\n"));
});

// -- createMac --------------------------------------------------------------

test("createMac.send: silence ends a request, a slow answer does not", async (t) => {
  let answer;
  const server = http.createServer((req, res) => answer(res));
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  t.after(() => (server.closeAllConnections(), server.close()));
  const mac = createMac({ hosts: [{ id: "mac-1", url: `http://127.0.0.1:${server.address().port}`, token: "key" }], versions: {} });
  const send = () => mac.send({ id: SCENE, host: "mac-1" }, "api", "/files?path=x", { method: "GET" }, 100);

  answer = async (res) => {
    for (const part of ["a", "b", "c", "d"]) {
      res.write(part);
      await sleep(50);
    }
    res.end();
  };
  assert.equal(await (await send()).text(), "abcd");
  answer = (res) => res.write("a"); // and then nothing
  await assert.rejects(send, (e) => e instanceof Unreachable && e.cause === "no answer in 0.1 s");
  answer = () => {};
  await assert.rejects(send, Unreachable);

  const says = (status, body) => (answer = (res) => res.writeHead(status).end(body));
  says(410, '{"reason": "low memory"}');
  await assert.rejects(send, (e) => e instanceof Gone && e.reason === "low memory");
  says(404, '{"error": "no such scene"}');
  await assert.rejects(send, Gone);
  for (const [status, body] of [[401, '{"error": "unknown key"}'], [502, "<html>"]]) {
    says(status, body);
    await assert.rejects(send, (e) => e instanceof Unreachable && e.cause === `HTTP ${status}`);
  }
  // the host answers, or the scene does: that is for the caller
  for (const [status, body] of [[404, '{"error": "no such file: x"}'], [409, '{"error": "busy"}'], [502, '{"error": "Blender does not answer"}'], [202, ""]]) {
    says(status, body);
    const res = await send();
    assert.deepEqual([res.status, await res.text()], [status, body]);
  }
});
