import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setImmediate as turn, setTimeout as sleep } from "node:timers/promises";
import { Template } from "e2b";
import { z } from "zod";
import activate from "../index.mjs";
import { BLENDER, MCP_FOR_BLENDER, templateName } from "../template/template.mjs";

/**
 * What stands around the plugin in the tests: E2B behind the global fetch, Blender hosts on local
 * ports (a real server: it sees the headers and the body as the network carries them) and the ctx of
 * the instance. index.mjs has no seam for tests: it takes fetch, Date and setInterval from the
 * globals and Template from the e2b package, and all of them can be replaced from here.
 */

export const E2B_KEY = "e2b-key-of-the-instance";
export const START = Date.UTC(2026, 0, 1);

const json = (status, body) => ({ status, headers: { "content-type": "application/json" }, body: JSON.stringify(body) });

// what template/bridex_api.py answers; anything else is its 404, and must not look like a job here
const API = /^(GET \/(health|jobs|jobs\/[^/]+|files|ls)|PUT \/files|POST \/(exec|spawn|screenshot|jobs\/[^/]+\/cancel))$/;

/** One scene behind the API of template/bridex_api.py and the MCP server, the same in both places. */
class FakeScene {
  files = new Map();
  jobs = new Map();
  saves = 0; // how many times the scene was written to a file
  waiting = []; // saves behind live code: Blender does one thing after the other
  blend = "blend"; // what a save writes, and the size it claims to have
  blendMB = 1;
  empty = false; // nothing but what Blender starts with
  broken = null; // the error of a save
  listing = null; // what /ls answers instead of the truth: code in a scene can take its API over

  api(method, target, body) {
    const u = new URL(target, "http://scene");
    const file = u.searchParams.get("path");
    if (!API.test(`${method} ${u.pathname}`)) return json(404, { error: "not found" });
    if (u.pathname === "/health") return json(200, { ok: true });
    if (u.pathname === "/files" && method === "PUT") {
      this.files.set(file, body);
      return json(200, { ok: true, path: file, size: body.length });
    }
    if (u.pathname === "/files") return this.files.has(file) ? { status: 200, headers: {}, body: this.files.get(file) } : json(404, { error: `no such file: ${file}` });
    if (u.pathname === "/ls") return json(200, { items: (this.listing ?? [...this.files.keys()].filter((f) => f.startsWith(`${file}/`))).map((f) => ({ path: f })), truncated: false });
    if (u.pathname === "/jobs") return json(200, [...this.jobs.values()]);
    if (u.pathname.startsWith("/jobs/")) {
      const job = this.jobs.get(u.pathname.split("/")[2]);
      if (job && u.pathname.endsWith("/cancel")) job.status = "cancelled";
      return job ? json(200, job) : json(404, { error: "unknown job" });
    }
    const args = JSON.parse(body);
    if (u.pathname === "/screenshot") {
      this.files.set("/work/previews/preview-1.png", Buffer.from("png"));
      return json(200, { path: "/work/previews/preview-1.png", width: 800, height: 600, elapsed_s: 1.5 });
    }
    const job = { id: `bj-${this.jobs.size + 1}`, kind: u.pathname === "/spawn" ? "background" : "live", label: args.label, status: "done", result: "", error: null, elapsed_s: 1 };
    if (/save_as_mainfile/.test(args.code ?? "")) {
      const live = [...this.jobs.values()].some((j) => j.kind === "live" && j.status === "running");
      if (live) {
        job.status = "running";
        this.waiting.push(() => this.#save(job, args.code));
      } else this.#save(job, args.code);
    }
    // a script asks for a job longer than the call waits
    if (/# long/.test(args.code)) job.status = "running";
    this.jobs.set(job.id, job);
    return json(200, job);
  }

  #save(job, code) {
    if (this.broken) return Object.assign(job, { status: "failed", error: this.broken });
    job.status = "done";
    if (this.empty) return void (job.result = "empty");
    const limit = Number(/getsize\([^)]*\) <= (\d+)/.exec(code)?.[1] ?? Infinity);
    this.files.set(/save_as_mainfile\(filepath="([^"]+)"/.exec(code)[1], Buffer.from(this.blend));
    this.saves++;
    job.result = this.blendMB * 1024 ** 2 <= limit ? "saved" : "too big";
  }

  finish(id) {
    Object.assign(this.jobs.get(id), { status: "done", result: "rendered", elapsed_s: 42 });
    for (const save of this.waiting.splice(0)) save();
  }

  mcp(body) {
    const msg = JSON.parse(body);
    if (msg.method === "initialize") return { ...json(200, { jsonrpc: "2.0", id: msg.id, result: {} }), headers: { "mcp-session-id": "session-1" } };
    if (msg.id === undefined) return { status: 202, headers: {}, body: "" };
    const content = msg.params.name === "look" ? { type: "image", data: Buffer.from("png").toString("base64") } : { type: "text", text: `ran ${msg.params.name}` };
    const answer = { jsonrpc: "2.0", id: msg.id, result: { content: [content] } };
    return { status: 200, headers: { "content-type": "text/event-stream" }, body: `event: message\ndata: ${JSON.stringify(answer)}\n\n` };
  }
}

/** E2B: its API and the ports of its sandboxes. `requests` holds everything that came in. */
export class FakeE2B {
  requests = [];
  sandboxes = new Map();
  started = 0;
  built = true; // the template is in the account
  hold = null; // (url) => a promise that the answer waits for; what was asked is done at once

  answer(method, url, headers, body) {
    this.requests.push({ method, url: url.href, headers, body: body?.toString() ?? "" });
    const door = /^(8000|8001)-(.+)\.e2b\.app$/.exec(url.hostname);
    if (door) {
      const scene = this.sandboxes.get(door[2]);
      if (!scene) return json(502, { error: "the sandbox was not found" });
      return door[1] === "8000" ? scene.mcp(body) : scene.api(method, url.pathname + url.search, body);
    }
    if (url.pathname === "/templates") return json(200, this.built ? [{ names: [templateName()], buildStatus: "ready" }] : []);
    if (url.pathname === "/sandboxes") {
      const id = `sbx${++this.started}`;
      this.sandboxes.set(id, new FakeScene());
      return json(201, { sandboxID: id, domain: null, trafficAccessToken: `traffic-${id}` });
    }
    const id = url.pathname.split("/")[2];
    if (!this.sandboxes.has(id)) return json(404, { message: `sandbox ${id} not found` });
    if (method === "DELETE") this.sandboxes.delete(id);
    return method === "GET" ? json(200, { sandboxID: id }) : { status: 204, headers: {}, body: null };
  }
}

/** host/bxhost.py as the plugin sees it. */
export class FakeHost {
  requests = [];
  scenes = new Map();
  closed = new Map(); // id -> reason
  closing = new Map(); // id -> reason: the host wants the place back, requests still pass
  versions = { protocol: 1, blender: BLENDER, mcp: MCP_FOR_BLENDER };
  full = null; // the reason not to accept, said by GET /health
  load = {}; // more of the answer to GET /health
  mode = "up"; // or "silent": takes the connection and never answers; "reset": breaks it
  hold = () => {}; // (req) => a promise that the answer waits for; what was asked is done at once
  onOpen = null; // instead of opening: a function (res) that answers POST /scenes

  constructor(id = "mac-1") {
    this.id = id;
    this.token = `key-of-${id}`;
  }

  async listen() {
    this.server = http.createServer((req, res) => void this.#serve(req, res));
    await new Promise((done) => this.server.listen(0, "127.0.0.1", done));
    this.url = `http://127.0.0.1:${this.server.address().port}`;
    return this;
  }

  close() {
    this.server.closeAllConnections();
    this.server.close();
  }

  get config() {
    return { id: this.id, url: this.url, token: this.token };
  }

  /** Requests as "METHOD /path". */
  get lines() {
    return this.requests.map((r) => `${r.method} ${r.path}`);
  }

  count(line) {
    return this.lines.filter((l) => l === line).length;
  }

  async #serve(req, res) {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    this.requests.push({ method: req.method, path: req.url, headers: req.headers, body: body.toString() });
    if (this.mode === "silent") return;
    if (this.mode === "reset") return req.socket.resetAndDestroy();
    const a = this.#answer(req, body, res);
    if (!a) return;
    await this.hold(req);
    res.writeHead(a.status, { ...a.headers, connection: "close" });
    res.end(a.body);
  }

  #answer(req, body, res) {
    if (req.headers.authorization !== `Bearer ${this.token}`) return json(401, { error: "unknown key" });
    if (req.headers["transfer-encoding"]) return json(411, { error: "send the body with a Content-Length" });
    if (req.url === "/health") return json(200, { ok: true, ...this.versions, scenes: this.scenes.size, max_scenes: 6, jobs: 0, cpu_renders: 0, accepting: !this.full, reason: this.full, ...this.load });
    if (req.url === "/scenes") {
      if (this.onOpen) return this.onOpen(res);
      const id = `mac-${String(this.scenes.size + this.closed.size + 1).padStart(12, "0")}`;
      this.scenes.set(id, new FakeScene());
      return json(200, { id, expires_at: 0 });
    }
    const [, id, rest] = /^\/scenes\/([^/]+)(\/.*)?$/.exec(req.url);
    if (this.closed.has(id)) return req.method === "DELETE" ? json(200, { ok: true }) : json(410, { reason: this.closed.get(id) });
    const scene = this.scenes.get(id);
    if (!scene) return json(404, { error: "no such scene" });
    if (rest === "/mcp") return scene.mcp(body);
    // the same door as API_PATH in host/bxhost.py: plain names only, nothing percent-encoded
    if (rest?.startsWith("/api")) return /^\/api(\/[\w-][\w.-]*)+(\?|$)/.test(rest) ? scene.api(req.method, rest.slice(4), body) : json(404, { error: "not found" });
    if (req.method === "DELETE") {
      this.shut(id, "deleted");
      return json(200, { ok: true });
    }
    return json(200, { id, status: this.closing.has(id) ? "closing" : "up", reason: this.closing.get(id) ?? null, expires_at: 0 });
  }

  shut(id, reason) {
    this.scenes.delete(id);
    this.closed.set(id, reason);
  }
}

export async function until(what, condition) {
  for (let i = 0; i < 500; i++) {
    if (condition()) return;
    await sleep(5);
  }
  throw new Error(`waited in vain: ${what}`);
}

/**
 * The world of one test. The clock (Date) and the plugin's intervals stand still until `pass`;
 * setTimeout and AbortSignal.timeout run in real time, or 1000 times faster with `hurry`: then a
 * test does not wait for the plugin to give up on a silent Mac.
 */
export function world(t) {
  t.mock.timers.enable({ apis: ["Date", "setInterval"], now: START });
  const e2b = new FakeE2B();
  const network = globalThis.fetch;
  let onTheWay = 0; // requests to Macs without an answer yet
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    const u = new URL(url);
    if (u.hostname.endsWith("e2b.app")) {
      const a = e2b.answer(init.method, u, init.headers, init.body);
      if (e2b.hold) await e2b.hold(u);
      return new Response(a.body, { status: a.status, headers: a.headers });
    }
    if (u.hostname !== "127.0.0.1") throw new Error(`a test must not reach ${u.host}`);
    onTheWay++;
    try {
      const res = await network(url, init);
      return new Response(await res.arrayBuffer(), { status: res.status, headers: res.headers });
    } finally {
      onTheWay--;
    }
  });
  // the plugin looks at a running build again and again: that must not keep the test process alive
  const later = globalThis.setTimeout;
  const soon = (ms) => (w.hurry && ms >= 1000 ? ms / 1000 : ms);
  t.mock.method(globalThis, "setTimeout", (f, ms, ...args) => later(f, soon(ms), ...args).unref());
  const limit = AbortSignal.timeout;
  // the shortest limits belong to requests that a test may want answered: a local server needs a few ms
  t.mock.method(AbortSignal, "timeout", (ms) => limit.call(AbortSignal, Math.min(ms, Math.max(50, soon(ms)))));
  t.mock.method(Template, "buildInBackground", async () => ({ templateId: "tpl", buildId: "build" }));
  t.mock.method(Template, "getBuildStatus", async () => ({ status: "building" }));

  const home = fs.mkdtempSync(path.join(os.tmpdir(), "e2b-blender-"));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const w = {
    e2b,
    home,
    hurry: false,
    logs: [],
    usage: [],
    notes: [], // what the artifacts say about themselves
    wakes: [],
    settled: [],
    pendingJobs: [], // what ctx.jobs keeps over a restart
    artifactsRoot: null, // an instance with its own place for the artifacts of all workspaces
    stateFile: path.join(home, "state", "e2b-blender", "sandboxes.json"),
    state: () => JSON.parse(fs.readFileSync(w.stateFile, "utf8")),
    artifact: (rel) => path.join(home, "workspaces", "team-a", "artifacts", rel),
    async host(id) {
      const h = await new FakeHost(id).listen();
      t.after(() => h.close());
      return h;
    },
    /** Moves the clock; the plugin's intervals fire on the way, each with the time to do its work. */
    async pass(seconds) {
      for (let left = seconds; left > 0; left -= 10) {
        t.mock.timers.tick(Math.min(left, 10) * 1000);
        for (let quiet = 0; quiet < 20; quiet = onTheWay ? 0 : quiet + 1) await turn();
      }
    },
    /** Activates the plugin, as at a start of the instance. */
    async plugin(config = {}) {
      const tools = new Map();
      const stops = [];
      let check;
      const say = (level) => (m) => w.logs.push(`${level}: ${m}`);
      const dir = (...p) => path.join(home, ...p);
      await activate({
        z,
        log: { info: say("info"), warn: say("warn") },
        config: { api_key: E2B_KEY, ...config },
        paths: {
          home,
          state: dir("state"),
          workspaceArtifacts: (ws) => (w.artifactsRoot ? path.join(w.artifactsRoot, ws) : dir("workspaces", ws, "artifacts")),
          workspaceSkills: (ws) => dir("workspaces", ws, "skills"),
          workspaceWorkdir: (ws) => dir("workspaces", ws, "workdir"),
        },
        artifacts: { annotate: (_, rel, note) => w.notes.push(`${rel}: ${note.description}`), mirror() {} },
        usage: { record: (u) => w.usage.push(u) },
        jobs: {
          track(job) {
            const id = `track-${w.pendingJobs.length + 1}`;
            w.pendingJobs.push({ id, ...job });
            return id;
          },
          settle(id, result) {
            w.settled.push({ id, ...result });
            w.pendingJobs = w.pendingJobs.filter((j) => j.id !== id);
          },
          pending: () => w.pendingJobs,
        },
        wakeAgent: (wake) => w.wakes.push(wake),
        withdrawWake() {},
        needsConfig: (m) => w.logs.push(`needs config: ${m}`),
        reportProblem() {},
        registerTool: (def) => tools.set(def.name, def),
        registerCheck: (f) => (check = f),
        registerStat() {},
        onShutdown: (f) => stops.push(f),
      });
      // the first look at the template is over
      await until("the template", () => e2b.requests.some((r) => r.url.endsWith("/templates")) && fs.existsSync(dir("state", "e2b-blender", "template.json")));
      return {
        tools,
        /** Settings, Plugins, Check. */
        check: () => check(),
        /** The text of a tool's answer. */
        async call(name, args = {}, task = "task-1") {
          const r = await tools.get(name).handler(args, { workspace: "team-a", agent: "modeler", taskId: task, sessionKey: `session-${task}` });
          return r.content.map((c) => c.text ?? `<${c.type}>`).join("\n");
        },
        stop: () => stops.forEach((f) => f()),
      };
    },
  };
  return w;
}
