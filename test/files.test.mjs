import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { world } from "./fakes.mjs";

/**
 * The plugin runs in the server, with the server's rights. Paths come from an agent, from links it can make
 * in its workspace and from code in a scene: none of them may lead out of the workspace.
 */

const SCENE = "sbx1";
const LEADS_OUT = /^error: .* is not a place in this workspace's artifacts \(/m;
const NOT_OURS = /^error: not a file in this workspace: .* \(a link on its path leads out of it, or nowhere\)/m;

/** A task with a scene in the cloud, a neighbour workspace and a file of the server. */
async function started(t, prepare = () => {}) {
  const w = world(t);
  const at = (...p) => path.join(w.home, ...p);
  const put = (file, text) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
    return file;
  };
  const link = (target, file) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.symlinkSync(target, file);
  };
  put(at("server", "secret.txt"), "secret of the server");
  put(at("workspaces", "team-b", "skills", "x", "SKILL.md"), "skill of team-b");
  prepare({ w, at, put, link });
  const plugin = await w.plugin();
  await plugin.call("blender_python", { code: "print(1)" });
  const scene = w.e2b.sandboxes.get(SCENE);
  scene.files.set("/work/out/a.png", Buffer.from("png"));
  /** What the instance has outside of team-a, to compare. */
  const outside = () => fs.globSync("{server,workspaces/team-b,escaped*,workspaces/{escaped,team-a/escaped}*}/**", { cwd: w.home }).sort().map((f) => (fs.statSync(at(f)).isFile() ? `${f}: ${fs.readFileSync(at(f), "utf8")}` : f));
  const before = outside();
  return { w, plugin, scene, at, put, link, untouched: () => assert.deepEqual(outside(), before) };
}

const sent = (w) => w.e2b.requests.filter((r) => r.method === "PUT").map((r) => [decodeURIComponent(r.url.split("path=")[1]), r.body]);

// -- into the artifacts -----------------------------------------------------

test("blender_pull does not write outside of the artifacts, whatever `to` says", async (t) => {
  const { w, plugin, untouched } = await started(t);
  for (const to of ["../../../escaped", "../escaped", "artifacts/../../escaped", "../../team-b/skills/x", "a/../../escaped", "../artifacts-old", ".."])
    for (const from of ["/work/out/a.png", "/work/out"]) {
      w.e2b.requests.length = 0;
      assert.match(await plugin.call("blender_pull", { paths: [from], to }), LEADS_OUT, to);
      assert.ok(!w.e2b.requests.some((r) => r.url.includes("/files")), "nothing is downloaded for it");
    }
  untouched();
  assert.ok(!fs.existsSync(path.join(w.home, "workspaces", "team-a")));
});

test("blender_pull does not follow a link out of the artifacts", async (t) => {
  const { plugin, at, link, untouched, w } = await started(t);
  link(at("server"), w.artifact("folder"));
  link(at("server", "secret.txt"), w.artifact("file/a.png"));
  link(at("server", "new.txt"), w.artifact("nowhere/a.png")); // a write would make the file it names
  link(at("escaped"), w.artifact("gone"));
  link(at("workspaces", "team-b"), w.artifact("neighbour"));
  for (const to of ["folder", "folder/deep/er", "file", "nowhere", "gone", "gone/deep", "neighbour/skills/x"]) assert.match(await plugin.call("blender_pull", { paths: ["/work/out/a.png"], to }), LEADS_OUT, to);
  untouched();
});

test("a listing that names files elsewhere: only those in the folder are pulled", async (t) => {
  const { w, plugin, scene, untouched } = await started(t);
  for (const f of ["/team-b/skills/x/SKILL.md", "/work/other/b.png"]) scene.files.set(f, Buffer.from("forged"));
  scene.listing = ["/team-b/skills/x/SKILL.md", "/work/out/../other/b.png", "/work/outside.png", "/work/out", "../x", null, 5, "/work/out/a.png"];
  assert.equal(await plugin.call("blender_pull", { paths: ["/work/out"], to: "got" }), "pulled 1 file(s) into artifacts:\nartifacts/got/a.png (0 KB)");
  assert.deepEqual(fs.readdirSync(w.artifact("got")), ["a.png"]);
  scene.listing = ["/team-b/skills/x/SKILL.md"];
  assert.equal(await plugin.call("blender_pull", { paths: ["/work/out/r"] }), "nothing found at those paths");
  untouched();
});

test("one file of a folder leads out: none is pulled, and the answer says which", async (t) => {
  const { w, plugin, scene, at, link, untouched } = await started(t);
  scene.files.set("/work/out/sub/b.png", Buffer.from("png"));
  link(at("server"), w.artifact("got/sub"));
  const answer = await plugin.call("blender_pull", { paths: ["/work/out"], to: "got" });
  assert.match(answer, LEADS_OUT);
  assert.ok(answer.includes("artifacts/got/sub/b.png"));
  assert.ok(!fs.existsSync(w.artifact("got/a.png")));
  untouched();
});

test("what the plugin saves by itself does not follow a link either", async (t) => {
  const { w, plugin, at, link, untouched } = await started(t, ({ w, at, link }) => link(at("server"), w.artifact("blender")));
  assert.match(await plugin.call("blender_preview", { views: ["front"] }), LEADS_OUT);
  assert.match(await plugin.call("blender_tool", { name: "look" }), LEADS_OUT);
  assert.match(await plugin.call("blender_stop", { save_blend: "chair" }), /^could not save the scene: .* is not a place in this workspace's artifacts/);
  await plugin.call("blender_python", { code: "print(1)" });
  await w.pass(1100); // idle: the save before the stop
  assert.ok(w.logs.some((l) => l.startsWith("warn: autosave") && l.includes("is not a place in this workspace's artifacts")), w.logs.join("\n"));
  untouched();
});

// -- out of the workspace ---------------------------------------------------

test("a link that leads out of the workspace is not read", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  link(at("server", "secret.txt"), w.artifact("one.txt"));
  link(at("server"), w.artifact("folder"));
  link(at("workspaces", "team-b", "skills", "x"), at("workspaces", "team-a", "skills", "x"));
  link(at("server", "none"), w.artifact("nowhere.txt"));
  w.e2b.requests.length = 0;
  for (const p of ["artifacts/one.txt", "artifacts/folder/secret.txt", "x/SKILL.md", "artifacts/nowhere.txt", w.artifact("one.txt")]) assert.match(await plugin.call("blender_push", { paths: [p] }), NOT_OURS, p);
  put(at("server", "kit", "run.py"), "print('secret')");
  link(at("server", "kit"), w.artifact("kit"));
  link(at("server", "kit", "run.py"), w.artifact("run.py"));
  for (const script of ["artifacts/kit/run.py", "artifacts/run.py"]) assert.match(await plugin.call("blender_python", { script }), NOT_OURS, script);
  for (const key of ["image", "mask"]) {
    put(w.artifact("sheet.png"), "sheet");
    assert.match(await plugin.call("blender_preview", { reference: { image: "artifacts/sheet.png", height_m: 1, [key]: "artifacts/one.txt" } }), NOT_OURS);
  }
  assert.ok(!JSON.stringify(w.e2b.requests).includes("secret"));
  assert.deepEqual(sent(w), []);
});

test("a file swapped for a link after it was looked at is not read", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  for (const n of ["a.py", "b.py"]) put(w.artifact(`kit/${n}`), "print(1)");
  w.e2b.requests.length = 0;
  w.e2b.hold = (u) => {
    if (!u.search.endsWith("a.py")) return;
    fs.rmSync(w.artifact("kit/b.py"));
    link(at("server", "secret.txt"), w.artifact("kit/b.py"));
  };
  assert.match(await plugin.call("blender_python", { script: "artifacts/kit/a.py" }), NOT_OURS);
  assert.deepEqual(sent(w), [["/work/scripts/kit/a.py", "print(1)"]]);
});

test("a link that leads out in one place does not hide the file in the next", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  link(at("server", "none"), at("workspaces", "team-a", "skills", "assets"));
  link(at("server"), at("workspaces", "team-a", "agents", "modeler", "skills", "assets"));
  assert.match(await plugin.call("blender_push", { paths: ["assets/tex.png"] }), NOT_OURS); // no place has it
  put(at("workspaces", "team-a", "work", "task-1", "assets", "tex.png"), "texture");
  assert.equal(await plugin.call("blender_push", { paths: ["assets/tex.png"] }), "assets/tex.png → /work/in/tex.png (7 B)");
  assert.deepEqual(sent(w), [["/work/in/tex.png", "texture"]]);
});

test("the answer does not tell whether a file of the server exists", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  put(at("server", "kit", "data.txt"), "secret");
  link(at("server", "kit"), w.artifact("link"));
  link(at("server", "secret.txt"), w.artifact("is.txt"));
  link(at("server", "none.txt"), w.artifact("not.txt"));
  const ask = async (p) => {
    const answers = [await plugin.call("blender_push", { paths: [p] }), await plugin.call("blender_python", { script: p }), await plugin.call("blender_preview", { reference: { image: p, height_m: 1 } })];
    for (const a of answers) assert.match(a, /^error: (not a file in this workspace|file not found): /);
    return answers.map((a) => a.replaceAll(path.basename(p), "<name>"));
  };
  // by name link/.. is the folder of the link, for the kernel it is the server's
  for (const [there, missing] of [
    [`${w.artifact("link")}/../secret.txt`, `${w.artifact("link")}/../none.txt`],
    [`${w.artifact("link")}/data.txt`, `${w.artifact("link")}/none.txt`],
    [w.artifact("is.txt"), w.artifact("not.txt")],
  ])
    assert.deepEqual(await ask(there), await ask(missing));
  assert.deepEqual(sent(w), []);
});

test("link/.. in an absolute path is the folder of the link, as everywhere in the plugin", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  put(at("server", "kit", "data.txt"), "secret");
  put(at("server", "run.py"), "print('secret')");
  link(at("server", "kit"), w.artifact("mine/link"));
  put(w.artifact("mine/run.py"), "print(1)");
  const p = `${w.artifact("mine/link")}/../run.py`;
  assert.match(await plugin.call("blender_python", { script: p }), /^uploaded 1 file\(s\) from mine\/ to \/work\/scripts\/mine\n/);
  assert.match(await plugin.call("blender_push", { paths: [p] }), / \(8 B\)$/);
  assert.deepEqual(sent(w), [["/work/scripts/mine/run.py", "print(1)"], ["/work/in/run.py", "print(1)"]]);
});

test("a file swapped for a link while others are sent: the same answer whether its target exists", async (t) => {
  for (const target of ["secret.txt", "none.txt"])
    await t.test(target, async (t) => {
      const { w, plugin, at, put, link } = await started(t);
      const swap = (file) => (fs.rmSync(file), link(at("server", target), file));
      for (const n of ["a.py", "b.py"]) put(w.artifact(`kit/${n}`), "print(1)");
      w.e2b.hold = (u) => u.search.endsWith("a.py") && swap(w.artifact("kit/b.py"));
      const refused = (p) => `error: not a file in this workspace: ${p} (a link on its path leads out of it, or nowhere)`;
      assert.equal(await plugin.call("blender_python", { script: "artifacts/kit/a.py" }), refused("b.py"));
      put(w.artifact("sheet.png"), "sheet");
      w.e2b.hold = (u) => u.pathname.endsWith("/timeout") && fs.existsSync(w.artifact("sheet.png")) && !fs.lstatSync(w.artifact("sheet.png")).isSymbolicLink() && swap(w.artifact("sheet.png"));
      const answer = await plugin.call("blender_preview", { reference: { image: "artifacts/sheet.png", height_m: 1 } });
      assert.equal(answer, `reference front: ${refused("sheet.png")}`);
    });
});

test("a script in the workspace, reached through a folder outside: that folder does not go along", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  put(at("server", "kit", "data.txt"), "secret");
  link(put(w.artifact("run.py"), "print(1)"), at("server", "kit", "run.py"));
  link(at("server", "kit"), w.artifact("kit"));
  assert.match(await plugin.call("blender_python", { script: "artifacts/kit/run.py" }, "task-2"), NOT_OURS);
  assert.deepEqual([sent(w), w.e2b.started], [[], 1]); // no sandbox for it either
});

test("links in the folder of a script stay behind", async (t) => {
  const { w, plugin, at, put, link } = await started(t);
  put(w.artifact("kit/run.py"), "print(1)");
  link(at("server", "secret.txt"), w.artifact("kit/data.txt"));
  link(at("server"), w.artifact("kit/more"));
  assert.match(await plugin.call("blender_python", { script: "artifacts/kit/run.py" }), /^uploaded 1 file\(s\) from kit\//);
  assert.deepEqual(sent(w), [["/work/scripts/kit/run.py", "print(1)"]]);
});

// -- what goes on working ---------------------------------------------------

for (const [name, place] of [
  ["in the workspace", () => {}],
  ["behind a link to another disk", ({ w, at, link }) => (fs.mkdirSync(at("disk", "team-a"), { recursive: true }), link(at("disk", "team-a"), w.artifact("")))],
  ["in a place of their own", ({ w, at }) => (w.artifactsRoot = at("disk"))],
  ["in a place of their own, behind a link", ({ w, at, link }) => (fs.mkdirSync(at("disk")), link(at("disk"), at("data")), (w.artifactsRoot = at("data")))],
])
  test(`artifacts ${name}: files go in and out`, async (t) => {
    let root;
    const { w, plugin, scene, put, link } = await started(t, (tools) => {
      place(tools);
      root = tools.w.artifactsRoot ? path.join(tools.w.artifactsRoot, "team-a") : path.join(tools.w.home, "workspaces", "team-a", "artifacts");
    });
    scene.files.set("/work/out/sub/..b.png", Buffer.from("odd name"));
    // the folder of the artifacts may not be there before the first file
    assert.match(await plugin.call("blender_pull", { paths: ["/work/out"], to: "artifacts/new/deep" }), /^pulled 2 file/);
    assert.equal(fs.readFileSync(path.join(root, "new/deep/sub/..b.png"), "utf8"), "odd name");
    put(path.join(root, "v1.png"), "v1");
    link("v1.png", path.join(root, "latest.png"));
    link("new", path.join(root, "same"));
    const files = ["artifacts/latest.png", "artifacts/same/deep/a.png", path.join(root, "v1.png")];
    assert.equal(await plugin.call("blender_push", { paths: files }), files.map((f) => `${f} → /work/in/${path.basename(f)} (${f.includes("deep") ? 3 : 2} B)`).join("\n"));
    assert.match(await plugin.call("blender_pull", { paths: ["/work/out/a.png"], to: "same" }), /^pulled 1 file/);
    assert.equal(fs.readFileSync(path.join(root, "new/a.png"), "utf8"), "png");
    put(path.join(root, "kit/run.py"), "print(1)");
    assert.match(await plugin.call("blender_python", { script: "artifacts/kit/run.py" }), /^uploaded 1 file/);
    assert.match(await plugin.call("blender_preview", { views: ["front"] }), /^<image>\nfront: artifacts\/blender/);
    assert.match(await plugin.call("blender_tool", { name: "look" }), /^image saved: artifacts\/blender\/task-1\/mcp-/);
    assert.match(await plugin.call("blender_push", { paths: ["artifacts/none.png", "x"] }), /^error: file not found: artifacts\/none\.png \(looked in artifacts\/none\.png\)$/);
    assert.match(await plugin.call("blender_push", { paths: ["artifacts/v1.png/x"] }), /^error: file not found: /);
    await w.pass(1100);
    assert.ok(fs.existsSync(path.join(root, "blender/task-1/autosave.blend")));
  });
