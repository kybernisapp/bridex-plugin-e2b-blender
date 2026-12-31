/**
 * The two places a scene can be in: an E2B sandbox ("cloud") and an own Mac ("mac", served by
 * host/bxhost.py). index.mjs talks to a scene through the same calls in both:
 *
 *   start(meta, timeoutS)   opens a scene -> the fields of its box that this place needs
 *                           (Macs take no meta and may all refuse: theirs is start(timeoutS) and
 *                           answers {scene, reasons}, see createMac)
 *   touch(box, seconds)     the scene lives that long from now -> {closing, reason}
 *   status(box)             -> {closing, reason}: its host is about to close it, and why
 *   stop(box)
 *   endpoint(box, door)     -> {url, headers} of its job and file API ("api") or its MCP server ("mcp")
 *   send(box, door, path, init, silenceMs)
 *                           fetch at that door. A Mac that sends nothing for silenceMs is given up on;
 *                           E2B's proxy answers for a sandbox that is gone, so the cloud needs no limit
 */

/** The scene does not exist any more. `reason`: why its host closed it, when it said so. */
export class Gone extends Error {
  constructor(message, reason = null) {
    super(message);
    this.reason = reason;
  }
}

/** The Mac does not answer: its scene may still be there. `cause`: what happened, for the log. */
export class Unreachable extends Error {}

/** `e2b(method, path, body)` asks E2B's API; its errors carry the HTTP status. */
export function createCloud({ e2b, template }) {
  const ask = async (method, box, rest = "", body) => {
    try {
      await e2b(method, `/sandboxes/${box.id}${rest}`, body);
    } catch (e) {
      throw e.status === 404 ? new Gone(e.message) : e;
    }
    // E2B announces nothing: a sandbox is there or gone
    return { closing: false, reason: null };
  };
  const endpoint = (box, door) => {
    const at = (port) => `https://${port}-${box.id}.${box.domain || "e2b.app"}`;
    return { url: door === "mcp" ? `${at(8000)}/mcp` : at(8001), headers: { "e2b-traffic-access-token": box.traffic } };
  };
  return {
    async start(meta, timeoutS) {
      const s = await e2b("POST", "/sandboxes", {
        templateID: template,
        timeout: timeoutS,
        secure: true,
        network: { allow_public_traffic: false },
        metadata: meta,
      });
      return { place: "cloud", id: s.sandboxID, domain: s.domain || null, traffic: s.trafficAccessToken };
    },
    touch: (box, seconds) => ask("POST", box, "/timeout", { timeout: seconds }),
    status: (box) => ask("GET", box),
    stop: (box) => ask("DELETE", box),
    endpoint,
    send(box, door, p, init) {
      const { url, headers } = endpoint(box, door);
      return fetch(`${url}${p}`, { ...init, headers: { ...headers, ...init.headers } });
    },
  };
}

// a host answers /health at once: a Mac that is off or asleep must not hold up the agent
const HEALTH_MS = 3_000;
// POST /scenes answers when Blender is ready, which the host itself waits up to 30 s for
const OPEN_MS = 40_000;
const ASK_MS = 10_000;
// the answer to DELETE comes after the processes and the folder are gone
const STOP_MS = 30_000;
// a Mac that did not answer is not asked for this long: not every new scene pays the wait
const LEFT_ALONE_MS = 60_000;
// the longest a host accepts
const MAX_TIMEOUT_S = 86_400;

const KEY_REFUSED = "HTTP 401";
const NOT_THE_HOST = "something else answers at its address";

/** The host answered, and the answer is no. */
class Refused extends Error {}

/** Why a request got no answer, in words without its address or key. */
const failure = (e, ms) => (e.name === "TimeoutError" ? `no answer in ${ms / 1000} s` : `no connection (${e.cause?.code ?? e.cause?.message ?? e.message})`);

/** The reason of a host for the agent: short, without the addresses that the check of the isolation names. */
const inShort = (reason) => (/^(a scene reaches|isolation is not proved)/.test(reason) ? "its isolation check failed" : reason.replace(/\s+/g, " ").slice(0, 100));

// the agent reads what to do, the log also `cause`: a refused key is not a Mac that is off
const unreachable = (cause) => new Unreachable("the Mac running this scene does not answer — try again in a minute", { cause });

const parsed = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null; // not from the host: something in between, or another server
  }
};

/**
 * hosts: [{id, url, token}], asked in this order. versions: {protocol, blender, mcp}, what a host must have.
 * start() returns {scene, reasons}: `scene` is null when no host took it, `reasons` [{id, reason, brief}] says
 * why those asked before did not: `reason` for the log, `brief` for the agent.
 * check() asks all hosts at once -> a line about each, for a person.
 */
export function createMac({ hosts, versions, fetch = globalThis.fetch, now = Date.now }) {
  const leftAlone = new Map(); // host id -> {until, why}

  async function ask(host, limitMs, method, p, body) {
    let res;
    let text;
    try {
      res = await fetch(`${host.url}${p}`, {
        method,
        headers: { authorization: `Bearer ${host.token}`, ...(body ? { "content-type": "application/json" } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
        // the host never redirects: whoever does is not the host
        redirect: "error",
        signal: AbortSignal.timeout(limitMs),
      });
      text = await res.text();
    } catch (e) {
      throw new Unreachable(failure(e, limitMs));
    }
    return { status: res.status, data: parsed(text) ?? {} };
  }

  async function answer(host, ...request) {
    const { status, data } = await ask(host, ...request);
    if (status === 200) return data;
    throw data.reason ? new Refused(data.reason) : new Unreachable(status === 401 ? KEY_REFUSED : `HTTP ${status}`);
  }

  /** What the host says about itself when it takes new scenes, an error with the reason when it does not. */
  async function ready(host) {
    const health = await answer(host, HEALTH_MS, "GET", "/health");
    if (!health.ok) throw new Unreachable(NOT_THE_HOST);
    for (const [key, name] of [["protocol", "protocol"], ["blender", "Blender"], ["mcp", "MCP for Blender"]])
      if (health[key] !== versions[key]) throw new Refused(`${name} ${health[key]}, needs ${versions[key]}`);
    if (!health.accepting) throw new Refused(health.reason ?? "no room");
    return health;
  }

  async function open(host, timeoutS) {
    await ready(host);
    // when this breaks off the scene may be open there: the host closes it when its time is over
    const scene = await answer(host, OPEN_MS, "POST", "/scenes", { timeout: Math.min(timeoutS, MAX_TIMEOUT_S), ...versions });
    if (!scene.id) throw new Unreachable("it opened a scene without an id");
    return scene.id;
  }

  const hostOf = (box) => {
    const host = hosts.find((h) => h.id === box.host);
    if (!host) throw new Gone("the Mac of this scene is not in the plugin's settings any more");
    return host;
  };

  // the host's own answers about a scene; a 404 of something else says nothing about it
  const isGone = (status, data) => status === 410 || (status === 404 && data?.error === "no such scene");
  const gone = ({ reason }) => new Gone(`this scene was closed by its host${reason ? `: ${reason}` : ""} — the next call opens a new one`, reason ?? null);

  const endpoint = (box, door) => {
    const host = hostOf(box);
    return { url: `${host.url}/scenes/${box.id}/${door}`, headers: { authorization: `Bearer ${host.token}` } };
  };

  /**
   * The answer is read here to its end: a Mac can also vanish in the middle of a file. The limit is on
   * the silence between two pieces, not on the whole transfer, whose size nobody knows.
   */
  async function send(box, door, p, init, silenceMs) {
    const { url, headers } = endpoint(box, door);
    const quiet = new AbortController();
    let timer;
    const listen = () => {
      clearTimeout(timer);
      timer = setTimeout(() => quiet.abort(new DOMException("silence", "TimeoutError")), silenceMs);
    };
    let res;
    const chunks = [];
    listen();
    try {
      res = await fetch(`${url}${p}`, { ...init, headers: { ...headers, ...init.headers }, redirect: "error", signal: quiet.signal });
      for await (const chunk of res.body ?? []) {
        chunks.push(chunk);
        listen();
      }
    } catch (e) {
      throw unreachable(failure(e, silenceMs));
    } finally {
      clearTimeout(timer);
    }
    // copied once: the last save of a scene can be large
    const body = new Uint8Array(chunks.reduce((n, chunk) => n + chunk.length, 0));
    let end = 0;
    for (const chunk of chunks) {
      body.set(chunk, end);
      end += chunk.length;
    }
    const text = () => new TextDecoder().decode(body);
    if (!res.ok) {
      const data = parsed(text());
      if (isGone(res.status, data)) throw gone(data ?? {});
      // the key is refused, or a gateway answers for a host that is not there: the host itself says why in JSON
      if (res.status === 401 || (res.status >= 502 && !data)) throw unreachable(`HTTP ${res.status}`);
    }
    // the part of a Response that index.mjs reads
    return { ok: res.ok, status: res.status, headers: res.headers, text: async () => text(), arrayBuffer: async () => body.buffer };
  }

  async function askScene(limitMs, method, box, rest = "", body) {
    const host = hostOf(box);
    const { status, data } = await ask(host, limitMs, method, `/scenes/${box.id}${rest}`, body).catch((e) => {
      throw unreachable(e.message);
    });
    if (isGone(status, data)) throw gone(data);
    if (status !== 200) throw unreachable(`HTTP ${status}`);
    if (method === "DELETE" ? !data.ok : data.id !== box.id) throw unreachable(NOT_THE_HOST);
    return { closing: data.status === "closing", reason: data.reason ?? null };
  }

  return {
    async start(timeoutS) {
      const reasons = [];
      for (const host of hosts) {
        const pause = leftAlone.get(host.id);
        if (pause && now() < pause.until) {
          reasons.push(pause.why);
          continue;
        }
        try {
          return { scene: { place: "mac", host: host.id, id: await open(host, timeoutS) }, reasons };
        } catch (e) {
          const why = { id: host.id, reason: e.message, brief: e instanceof Refused ? inShort(e.message) : "no answer" };
          if (!(e instanceof Refused)) leftAlone.set(host.id, { until: now() + LEFT_ALONE_MS, why });
          reasons.push(why);
        }
      }
      return { scene: null, reasons };
    },
    check: () =>
      Promise.all(
        hosts.map(async (host) => {
          const state = await ready(host).then(
            // a host that does not tell its limit is not given one here
            ({ scenes, max_scenes: max }) => `ready, ${max ? `${scenes} of ${max} scenes` : `${scenes} scene(s) open`}`,
            (e) => (e instanceof Refused ? e.message : e.message === KEY_REFUSED ? "refuses the key of this instance" : "no answer"),
          );
          return `${host.id}: ${state}`;
        }),
      ),
    touch: (box, seconds) => askScene(ASK_MS, "POST", box, "/timeout", { timeout: Math.min(seconds, MAX_TIMEOUT_S) }),
    status: (box) => askScene(ASK_MS, "GET", box),
    stop: (box) => askScene(STOP_MS, "DELETE", box),
    endpoint,
    send,
  };
}

/**
 * The hosts in the plugin's settings. `resolve` replaces ${NAME} from the environment. A wrong entry is
 * skipped and named, never quoted: fetch puts a header or an address it does not like into its error,
 * so a key with a line break or an address with a password would end up in the logs from there.
 */
export function readHosts(entries, resolve, warn) {
  if (entries && !Array.isArray(entries)) warn("mac_hosts is not a list of {id, url, token} — ignored");
  const hosts = [];
  for (const [i, entry] of (Array.isArray(entries) ? entries : []).entries()) {
    const id = resolve(entry?.id).trim();
    const token = resolve(entry?.token).trim();
    const address = resolve(entry?.url).trim();
    const url = URL.canParse(address) ? new URL(address) : null;
    const wrong = !id
      ? "it has no id"
      : hosts.some((h) => h.id === id)
        ? "another one has the same id"
        : !url || !/^https?:$/.test(url.protocol) || url.username || url.password
          ? "its url is not a plain http(s) address"
          : !/^[!-~]+$/.test(token)
            ? "its token is empty or not a key"
            : null;
    if (wrong) warn(`mac_hosts: ${id || `entry ${i + 1}`} is skipped — ${wrong}`);
    else hosts.push({ id, url: (url.origin + url.pathname).replace(/\/+$/, ""), token });
  }
  return hosts;
}
