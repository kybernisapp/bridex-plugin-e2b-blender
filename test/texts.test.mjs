import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { z } from "zod";
import { BLENDER, templateName } from "../template/template.mjs";
import { until, world } from "./fakes.mjs";

const SCENE = "mac-000000000001";
const KEY = "team-a:task-1";
const SAVE = "artifacts/blender/task-1/autosave.blend";
const DONE = "job bj-1 (live scene): done after 1 s";
const ON_MAC = "[This scene runs on a Mac with a GPU: Cycles renders use it whatever device the script sets.]";
const IN_CLOUD = (reason) => `[This scene runs in the cloud without a GPU — the Mac did not take it: ${reason}.]`;

const work = (plugin, task) => plugin.call("blender_python", { code: "print(1)" }, task);

/** The tools as an agent sees them. */
const described = (plugin) =>
  Object.fromEntries([...plugin.tools.values()].map((d) => [d.name, { description: d.description, schema: z.toJSONSchema(z.object(d.schema)) }]));

// -- without Macs -----------------------------------------------------------

// Every text an agent or a person got from 0.4.0. Recorded with its index.mjs, in a copy of this repository:
//   git show 943acef:index.mjs > index.mjs && RECORD=1 node --test test/texts.test.mjs
const FIXTURE = new URL("fixtures/texts-0.4.0.json", import.meta.url);

async function everyText(t) {
  const texts = {};
  await t.test("a task and its sandboxes", async (t) => {
    const w = world(t);
    const plugin = await w.plugin({ max_life_s: 3000 });
    texts.tools = described(plugin);
    const file = w.artifact("in/chair.png");
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, "texture");
    const answers = (texts.answers = []);
    const call = async (...args) => answers.push(await plugin.call(...args));
    const without = async () => {
      await call("blender_job");
      await call("blender_pull", { paths: ["/work/in"] });
      await call("blender_stop");
    };
    await without();
    await call("blender_python", { code: "print(1)" });
    await call("blender_push", { paths: ["artifacts/in/chair.png"] });
    for (const shading of ["clay", "material"]) await call("blender_preview", { views: ["front", "camera"], shading });
    await call("blender_tool", { name: "get_scene_info" });
    await call("blender_pull", { paths: ["/work/in"] });
    await call("blender_job");
    await w.pass(1100); // idle, the scene is saved
    await without();
    await call("blender_python", { code: "# long", background: true });
    w.e2b.sandboxes.clear(); // E2B forgot it, with the job
    await w.pass(20);
    await call("blender_python", { code: "print(1)" });
    for (let i = 0; i < 2; i++) {
      await w.pass(1050);
      await call("blender_python", { code: "print(1)" });
    }
    await w.pass(910); // the longest life
    await call("blender_python", { code: "# long", background: true });
    await call("blender_stop", { save_blend: "chair" });
    await call("blender_template");
    texts.check = await plugin.check();
    Object.assign(texts, { notes: w.notes, usage: w.usage, settled: w.settled, wakes: w.wakes });
  });
  await t.test("the template is being built", async (t) => {
    const w = world(t);
    w.e2b.built = false;
    const plugin = await w.plugin();
    texts.building = [await work(plugin), await plugin.call("blender_template"), await plugin.check()];
  });
  return JSON.parse(JSON.stringify(texts).replaceAll(templateName(), "<template>"));
}

test("without Macs: every text of 0.4.0", async (t) => {
  const texts = await everyText(t);
  if (process.env.RECORD) fs.writeFileSync(FIXTURE, `${JSON.stringify(texts, null, 1)}\n`);
  assert.deepEqual(texts, JSON.parse(fs.readFileSync(FIXTURE, "utf8")));
});

// -- where the scene is -----------------------------------------------------

test("on a Mac: the first answer says so, once per scene", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const config = { mac_hosts: [mac.config] };
  const plugin = await w.plugin(config);
  assert.equal(await work(plugin), `${ON_MAC}\n${DONE}`);
  assert.equal(await work(plugin), DONE.replace("bj-1", "bj-2"));
  plugin.stop();
  const after = await w.plugin(config);
  assert.equal(await work(after), DONE.replace("bj-1", "bj-3"));
  // whatever tool opened the scene, also when its call failed
  assert.match(await after.call("blender_push", { paths: ["artifacts/none.png"] }, "task-2"), /^\[This scene runs on a Mac.*\]\nerror: file not found/);
  // the next scene of the task: first that it is new, then where it is
  mac.shut(SCENE, "low memory");
  const [notice, place, answer] = (await work(after)).split("\n");
  assert.match(notice, /^\[A NEW sandbox was started/);
  assert.deepEqual([place, answer], [ON_MAC, DONE]);
});

test("two first calls at once: one of them says where the scene is", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  const answers = await Promise.all([work(plugin), work(plugin)]);
  assert.equal(answers.filter((a) => a.includes(ON_MAC)).length, 1);
});

const REFUSES = (status, reason) => (mac) => (mac.onOpen = (res) => void res.writeHead(status).end(JSON.stringify({ reason })));

for (const [name, spoil, reason] of [
  ["is full", (mac) => (mac.full = "all 6 scenes are open"), "all 6 scenes are open"],
  ["is full by the time the scene opens", REFUSES(503, "low memory"), "low memory"],
  ["has another Blender", (mac) => (mac.versions = { ...mac.versions, blender: "5.2.2" }), `Blender 5.2.2, needs ${BLENDER}`],
  ["lets a scene into the home network", (mac) => (mac.full = "a scene reaches 192.0.2.1 port 80"), "its isolation check failed"],
  ["cannot check its isolation", (mac) => (mac.full = "isolation is not proved: 192.0.2.1 port 80: timeout"), "its isolation check failed"],
  ["breaks the connection", (mac) => (mac.mode = "reset"), "no answer"],
  ["does not know the key", (mac) => (mac.token = "another"), "no answer"],
  ["has a gateway that answers for it", (mac) => (mac.onOpen = (res) => void res.writeHead(502).end("<html>")), "no answer"],
])
  test(`in the cloud because the Mac ${name}: the first answer says so, once`, async (t) => {
    const w = world(t);
    const [one, two] = [await w.host("mac-1"), await w.host("mac-2")];
    const plugin = await w.plugin({ mac_hosts: [one.config, two.config] });
    spoil(one);
    two.full = "3 jobs are running"; // the reason is that of the first Mac
    assert.equal(await work(plugin), `${IN_CLOUD(reason)}\n${DONE}`);
    assert.equal(await work(plugin), DONE.replace("bj-1", "bj-2"));
    // also while a silent Mac is left alone
    assert.equal(await work(plugin, "task-2"), `${IN_CLOUD(reason)}\n${DONE}`);
  });

test("the second Mac takes the scene: nothing is said about the first", async (t) => {
  const w = world(t);
  const [one, two] = [await w.host("mac-1"), await w.host("mac-2")];
  one.full = "low memory";
  assert.equal(await work(await w.plugin({ mac_hosts: [one.config, two.config] })), `${ON_MAC}\n${DONE}`);
});

test("with Macs the descriptions do not say that there is no GPU, the rest is unchanged", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const now = described(await w.plugin({ mac_hosts: [mac.config] }));
  const old = JSON.parse(fs.readFileSync(FIXTURE, "utf8")).tools;
  const change = (tool, was, is) => {
    assert.ok(old[tool].description.includes(was), was);
    old[tool].description = old[tool].description.replace(was, is);
  };
  change(
    "blender_python",
    "The sandbox has no GPU: render with Cycles (low samples for previews); EEVEE is very slow here.",
    "Some sandboxes have a GPU, others do not: the first answer says which one you got. " +
      `One with a GPU runs on a Mac of this instance's owner; "sandbox" in these texts means it too. ` +
      "Render with Cycles (low samples for previews); EEVEE is fast with a GPU (0.4 s for a small frame) and very slow without one. " +
      'A bake uses the GPU only when the script sets scene.cycles.device = "GPU". ' +
      "On a Mac, shell commands and other system programs that a script starts do not see /work and /tmp: use Python for files there.",
  );
  change("blender_preview", "a quick Cycles CPU render", "a quick Cycles render");
  change("blender_tool", "rendered is EEVEE on the CPU, ~30 s", "rendered is EEVEE, ~30 s without a GPU");
  change("blender_template", "every sandbox starts from it", "every sandbox in the cloud starts from it, one on a Mac does not need it");
  assert.deepEqual(now, old);
});

// -- what is written down about a scene -------------------------------------

test("files, spend and jobs of a scene on a Mac name the Mac and its Blender", async (t) => {
  const w = world(t);
  const mac = await w.host("studio");
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_preview", { views: ["front"] });
  mac.scenes.get(SCENE).files.set("/work/out/a.png", Buffer.from("png"));
  await plugin.call("blender_pull", { paths: ["/work/out/a.png"] });
  await plugin.call("blender_python", { code: "# long", background: true });
  assert.deepEqual(w.pendingJobs.map((j) => j.model), [`blender-${BLENDER}`]);
  await plugin.call("blender_stop", { save_blend: "chair" });
  assert.deepEqual(w.notes, [
    "blender/task-1/previews/preview-1-front-clay.png: Blender preview render (front, clay, 800×600, Cycles GPU) of the live scene",
    "blender/task-1/a.png: Blender (own Mac studio): /work/out/a.png",
    "blender/task-1/out/chair.blend: Blender scene saved from the own Mac studio",
  ]);
  assert.deepEqual(w.usage.map((u) => [u.kind, u.model]), [["mac:blender", `blender-${BLENDER}`]]);
});

test("jobs in the cloud keep the name of the template, also with Macs", async (t) => {
  const w = world(t);
  const mac = await w.host();
  mac.full = "low memory";
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await plugin.call("blender_python", { code: "# long", background: true });
  await plugin.call("blender_stop");
  assert.deepEqual([w.settled.length, w.usage[0].model], [1, templateName()]);
});

// -- the last save of a scene that is gone ----------------------------------

const GO_ON = "To go on from it, blender_push it";

async function savedOnce(t) {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config], idle_s: 7200 });
  await work(plugin);
  await w.pass(600); // the save on schedule
  await until("the save", () => w.state()[KEY].savedRel);
  return { w, mac, plugin };
}

test("a save that holds everything: the text of 0.4.0", async (t) => {
  const { w, mac, plugin } = await savedOnce(t);
  await w.pass(420);
  mac.shut(SCENE, "low memory");
  assert.ok((await work(plugin)).includes(` EMPTY — its scene was saved before it stopped: ${SAVE}. ${GO_ON}`));
});

test("a save older than the last change: how old, in every text about it", async (t) => {
  const { w, mac, plugin } = await savedOnce(t);
  await w.pass(420);
  await work(plugin);
  mac.shut(SCENE, "low memory");
  await w.pass(20);
  assert.match(await plugin.call("blender_job"), new RegExp(`\\(closed by its host: low memory\\)\\. Its last save, 7 min before the last change: ${SAVE}\\]$`));
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, 7 min before the last change: ${SAVE}. What changed after it is lost. ${GO_ON}`));

  // the next scene is lost before it was saved, 12 min after that save
  await w.pass(300);
  await work(plugin);
  mac.shut("mac-000000000002", "low memory");
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, from an earlier scene of this task, 12 min before the last change: ${SAVE}. What changed after it is lost. ${GO_ON}`));
});

test("a change right after the save", async (t) => {
  const { w, mac, plugin } = await savedOnce(t);
  await w.pass(10);
  await work(plugin);
  mac.shut(SCENE, "low memory");
  assert.ok((await work(plugin)).includes(`its last save, less than a minute before the last change: ${SAVE}`));
});

test("a save that arrives when its scene is gone already: how old it is, too", async (t) => {
  const w = world(t);
  const mac = await w.host();
  const plugin = await w.plugin({ mac_hosts: [mac.config], idle_s: 7200 });
  await work(plugin);
  await w.pass(590);
  let arrive;
  const arrived = new Promise((done) => (arrive = done));
  mac.hold = (req) => req.url.endsWith("autosave.blend") && arrived;
  t.mock.timers.tick(10_000);
  await until("the download", () => mac.lines.some((l) => l.endsWith("autosave.blend")));
  t.mock.timers.tick(180_000);
  await work(plugin);
  mac.shut(SCENE, "low memory");
  t.mock.timers.tick(20_000);
  await until("the end of the scene", () => !w.state()[KEY]);
  arrive();
  await until("the save", () => w.logs.some((l) => l.includes("scene saved to")));
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, 3 min before the last change: ${SAVE}. What changed after it is lost.`));
});

test("a scene with nothing to save: the last save is that of an earlier one, and nothing is lost", async (t) => {
  const { w, mac, plugin } = await savedOnce(t);
  mac.shut(SCENE, "low memory");
  await w.pass(20);
  await plugin.call("blender_python", { code: "print(1)", background: true });
  mac.shut("mac-000000000002", "low memory");
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, from an earlier scene of this task: ${SAVE}. ${GO_ON}`));
});

/** A scene in the cloud that was saved before it stopped, 20 min ago; the next one opens on the Mac. */
async function savedInCloud(t) {
  const w = world(t);
  const mac = await w.host();
  mac.full = "no room";
  const plugin = await w.plugin({ mac_hosts: [mac.config] });
  await work(plugin);
  await w.pass(1100); // idle
  assert.equal(w.e2b.sandboxes.size, 0);
  mac.full = null;
  await w.pass(1200);
  return { w, mac, plugin };
}

test("a save made in the cloud, then a scene on a Mac that is lost unsaved: whose save it is and how old", async (t) => {
  const { mac, plugin } = await savedInCloud(t);
  assert.ok((await work(plugin)).includes(` EMPTY — its scene was saved before it stopped: ${SAVE}. ${GO_ON}`)); // about the scene in the cloud
  mac.shut(SCENE, "low memory");
  // it was saved at 1080 s, the change came at 2300 s
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, from an earlier scene of this task, 20 min before the last change: ${SAVE}. What changed after it is lost. ${GO_ON}`));
});

test("a save made in the cloud, then a scene on a Mac with nothing to save", async (t) => {
  const { mac, plugin } = await savedInCloud(t);
  await plugin.call("blender_python", { code: "print(1)", background: true });
  mac.shut(SCENE, "low memory");
  assert.ok((await work(plugin)).includes(` EMPTY — its last save, from an earlier scene of this task: ${SAVE}. ${GO_ON}`));
});

test("a save without its time, kept by an earlier version: no age is made up", async (t) => {
  const { w, mac, plugin } = await savedInCloud(t);
  await work(plugin);
  plugin.stop();
  const state = w.state();
  delete state[KEY].fileAt;
  fs.writeFileSync(w.stateFile, JSON.stringify(state));
  const after = await w.plugin({ mac_hosts: [mac.config] });
  mac.shut(SCENE, "low memory");
  assert.ok((await work(after)).includes(` EMPTY — its last save, from an earlier scene of this task, older than the last change: ${SAVE}. What changed after it is lost. ${GO_ON}`));
});

// -- Settings, Plugins, Check -----------------------------------------------

test("the check names every Mac and stays green without them", async (t) => {
  const w = world(t);
  const [ready, older, old, full, key, silent, mute, off] = await Promise.all(["ready", "older", "old", "full", "key", "silent", "mute", "off"].map((id) => w.host(id)));
  const macs = [ready, older, old, full, key, silent, mute, off];
  const configs = macs.map((m) => m.config);
  ready.load = { scenes: 2 };
  older.load = { scenes: 2, max_scenes: undefined }; // a host that does not tell its limit
  old.versions = { ...old.versions, blender: "5.2.2" };
  full.full = "all 6 scenes are open";
  key.token = "another";
  silent.mode = mute.mode = "silent"; // 3 s each: one after the other they would take 6
  off.close();
  const plugin = await w.plugin({ mac_hosts: configs });
  const t0 = performance.now();
  const { ok, message } = await plugin.check();
  assert.ok(performance.now() - t0 < 3500, "asked side by side");
  assert.equal(ok, true);
  assert.deepEqual(message.split("\n"), [
    `template ${templateName()} (this plugin's own, the same name in every account) is built in this E2B account and ready`,
    "ready: ready, 2 of 6 scenes",
    "older: ready, 2 scene(s) open",
    `old: Blender 5.2.2, needs ${BLENDER}`,
    "full: all 6 scenes are open",
    "key: refuses the key of this instance",
    "silent: no answer",
    "mute: no answer",
    "off: no answer",
  ]);
  for (const { token, url } of configs) assert.ok(!message.includes(token) && !message.includes(url));
  assert.ok(macs.every((m) => m.count("POST /scenes") === 0));
});

test("the check is red without the template, whatever the Macs say", async (t) => {
  const w = world(t);
  w.e2b.built = false;
  const mac = await w.host();
  const { ok, message } = await (await w.plugin({ mac_hosts: [mac.config] })).check();
  assert.equal(ok, false);
  assert.match(message, /^The Blender sandbox template is being built .*\nmac-1: ready, 0 of 6 scenes$/);
});
