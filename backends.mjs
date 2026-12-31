/**
 * The two places a scene can be in: an E2B sandbox ("cloud") and an own Mac ("mac", served by
 * host/bxhost.py). index.mjs talks to a scene through the same calls in both:
 *
 *   start(meta, timeoutS)   opens a scene -> the fields of its box that this place needs
 *   touch(box, seconds)     the scene lives that long from now -> {closing, reason}
 *   status(box)             -> {closing, reason}: its host is about to close it, and why
 *   stop(box)
 *   endpoint(box, door)     -> {url, headers} of its job and file API ("api") or its MCP server ("mcp")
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
    endpoint(box, door) {
      const at = (port) => `https://${port}-${box.id}.${box.domain || "e2b.app"}`;
      return { url: door === "mcp" ? `${at(8000)}/mcp` : at(8001), headers: { "e2b-traffic-access-token": box.traffic } };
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

const NOT_THE_HOST = "something else answers at its address";

/** The host answered, and the answer is no. */
class Refused extends Error {}

/**
 * hosts: [{id, url, token}], asked in this order. versions: {protocol, blender, mcp}, what a host must have.
 * start() returns null when no host took the scene; `lastReasons` [{id, reason}] says why.
 */
export function createMac({ hosts, versions, fetch = globalThis.fetch, now = Date.now }) {
  const leftAlone = new Map(); // host id -> {until, reason}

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
      throw new Unreachable(e.name === "TimeoutError" ? `no answer in ${limitMs / 1000} s` : `no connection (${e.cause?.code ?? e.cause?.message ?? e.message})`);
    }
    let data = null;
    try {
      data = JSON.parse(text);
    } catch {
      /* not from the host: something in between, or another server */
    }
    return { status: res.status, data: data ?? {} };
  }

  async function open(host, meta, timeoutS) {
    const answer = async (...request) => {
      const { status, data } = await ask(host, ...request);
      if (status === 200) return data;
      throw data.reason ? new Refused(data.reason) : new Unreachable(`HTTP ${status}`);
    };
    const health = await answer(HEALTH_MS, "GET", "/health");
    if (!health.ok) throw new Unreachable(NOT_THE_HOST);
    for (const [key, name] of [["protocol", "protocol"], ["blender", "Blender"], ["mcp", "MCP for Blender"]])
      if (health[key] !== versions[key]) throw new Refused(`${name} ${health[key]}, needs ${versions[key]}`);
    if (!health.accepting) throw new Refused(health.reason ?? "no room");
    // when this breaks off the scene may be open there: the host closes it when its time is over
    const scene = await answer(OPEN_MS, "POST", "/scenes", { timeout: Math.min(timeoutS, MAX_TIMEOUT_S), ...versions, metadata: meta });
    if (!scene.id) throw new Unreachable("it opened a scene without an id");
    return scene.id;
  }

  const hostOf = (box) => {
    const host = hosts.find((h) => h.id === box.host);
    if (!host) throw new Gone("the Mac of this scene is not in the plugin's settings any more");
    return host;
  };

  async function askScene(limitMs, method, box, rest = "", body) {
    const host = hostOf(box);
    // the agent reads what to do, the log also `cause`: a refused key is not a Mac that is off
    const unreachable = (cause) => new Unreachable("the Mac running this scene does not answer — try again in a minute", { cause });
    const { status, data } = await ask(host, limitMs, method, `/scenes/${box.id}${rest}`, body).catch((e) => {
      throw unreachable(e.message);
    });
    if (status === 404 || status === 410) throw new Gone(`its Mac has no scene ${box.id}`, data.reason ?? null);
    if (status !== 200) throw unreachable(`HTTP ${status}`);
    if (method === "DELETE" ? !data.ok : data.id !== box.id) throw unreachable(NOT_THE_HOST);
    return { closing: data.status === "closing", reason: data.reason ?? null };
  }

  const mac = {
    lastReasons: [],
    async start(meta, timeoutS) {
      const reasons = [];
      let started = null;
      for (const host of hosts) {
        const pause = leftAlone.get(host.id);
        if (pause && now() < pause.until) {
          reasons.push({ id: host.id, reason: pause.reason });
          continue;
        }
        try {
          started = { place: "mac", host: host.id, id: await open(host, meta, timeoutS) };
          break;
        } catch (e) {
          if (!(e instanceof Refused)) leftAlone.set(host.id, { until: now() + LEFT_ALONE_MS, reason: e.message });
          reasons.push({ id: host.id, reason: e.message });
        }
      }
      mac.lastReasons = reasons;
      return started;
    },
    touch: (box, seconds) => askScene(ASK_MS, "POST", box, "/timeout", { timeout: Math.min(seconds, MAX_TIMEOUT_S) }),
    status: (box) => askScene(ASK_MS, "GET", box),
    stop: (box) => askScene(STOP_MS, "DELETE", box),
    endpoint(box, door) {
      const host = hostOf(box);
      return { url: `${host.url}/scenes/${box.id}/${door}`, headers: { authorization: `Bearer ${host.token}` } };
    },
  };
  return mac;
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
