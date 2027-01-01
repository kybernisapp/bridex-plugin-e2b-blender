# bridex-plugin-e2b-blender

Blender for [Bridex](https://bridex.app) agents in an isolated cloud sandbox
([E2B](https://e2b.dev)). One sandbox per task, started on first use (~2 s —
the template snapshot already has Blender running), stopped by the agent, after
idle time, or at a maximum life. No keys ever enter the sandbox: files go in and
out through the plugin; the sandbox ports are private (E2B traffic token). Scenes
can also open on [your own Mac](#your-own-mac) with its GPU, and in the cloud when
the Mac has no room.

## Tools

| Tool | What it does |
|---|---|
| `blender_python` | Python (bpy) in the live scene — inline `code`, or a `script` file from a skill, artifacts or the task's checkout with `argv` (its folder goes along, subfolders too; unchanged files are not sent again; the folder's modules are imported fresh on every run). Waits inline up to `sync_s` (150 s); longer work continues as a background job and wakes the agent. `background: true` runs a separate `blender -b` on a copy of the scene for known-long work (renders, bakes, exports). stdout, full traceback and elapsed seconds come back. |
| `blender_job` | Status / cancel / list background jobs. |
| `blender_preview` | Quick Cycles render of the live scene into artifacts, returned as a picture: through the scene camera or from given `views` (front/back/left/right/top orthographic — one shared scale per call, reported in mm per px — three_quarter, and `custom` from `azimuth`/`elevation`/`lens`), framing everything or the named `objects`. `shading`: clay or silhouette; `game_px`: rendered at game size and enlarged with hard pixels. `reference`: the model against one orthographic view of a reference sheet, registered in world units (camera on the crop's exact world window, from `m_per_px` or `height_m` and the world `origin`) — a diff picture plus IoU, height, centre offset, width by band and landmark offsets in cm. |
| `blender_push` | Workspace files (artifacts, skill files, the task's checkout) into the sandbox. |
| `blender_pull` | Sandbox files/folders into the task's artifacts, with provenance: a folder's contents land in `to` (subfolders kept), up to 500 files, more is reported. |
| `blender_tool` | Any tool of the upstream MCP for Blender server (scene info, bpy API lookup, Poly Haven, Sketchfab, …). |
| `blender_stop` | Stop now; optionally save the scene as `.blend` into artifacts first. |
| `blender_template` | The sandbox template in your E2B account: ready, building or failed — with the end of a failed build's log; `retry=true` starts a failed build again (once in 30 min). |

Before a timer stops a sandbox (idle or max life), a scene the agent built in it is saved to `artifacts/blender/<task>/autosave.blend`, and the next sandbox of the task says so; the last 15 minutes of a sandbox's life are announced in tool results.

Sandbox time is recorded as spend (`e2b:blender`, seconds × `price_per_hour_usd`; `mac:blender` at 0 on your own Mac).

## Install

Catalog install from Settings → Plugins, or drop this folder into
`$BRIDEX_HOME/plugins/e2b-blender/`. Config (`plugins.e2b-blender.config`):

```yaml
api_key: ${E2B_API_KEY}   # or the key itself
template: ""             # empty = the plugin builds its own in your account
idle_s: 1200
max_life_s: 3600
sync_s: 150
price_per_hour_usd: 0.33  # 4 vCPU / 8 GB at E2B list prices
mac_hosts: []             # see "Your own Mac"
mac_max_life_s: 14400
```

## Template

`template/` — Blender 5.3 (headless) + [MCP for Blender](https://github.com/ahujasid/blender-mcp)
(unchanged, served over HTTP on :8000/mcp) + a small stdlib job/file API on :8001
(`bridex_api.py`). `headless.py` runs the addon in `blender -b` (its timer-driven
queue does not tick without a UI) and renders previews with Cycles on the CPU.

The plugin's own Python for the live scene — preview cameras and shading,
game-size pixels, the reference comparison — is not part of the template: it
lives in `sandbox/` and is sent to the job API with each call (`POST /exec`), so
changing it never rebuilds the template.

A template belongs to one E2B team, so the plugin builds it itself, in the
account of the key it is given (`template/template.mjs`): on activation it looks
for `bridex-blender-<hash of the template files>` and, when missing, builds it in
E2B's cloud in the background. Agents asking for Blender meanwhile are told to
come back in a few minutes; Settings → Plugins → Check shows the state (and
retries a failed build). A new plugin version with changed template files builds
its own new template the same way. Set `template` in the config only to use one
you built yourself.

## Your own Mac

A new scene opens on the first Mac in `mac_hosts` that has room, and in the cloud
when none has (a silent Mac costs 3 s, then it is left alone for a minute). The
tools and the agents' scripts stay the same: Cycles renders go to the GPU even when a
script asks for the CPU. One render of 19 frames took 1370 s in the cloud and 45 to
80 s on an M5 Pro. The first answer of a scene tells the agent where it is.

A Mac can go away without a word, so a changed scene is saved to artifacts every
10 min there. A scene whose file is over 200 MB is saved only before it closes: when its
Mac vanishes, everything since the last smaller save is lost. After a minute of silence a
scene is given up, and the next call opens a new one and names the last save. Leave
`mac_hosts` empty and nothing of this section applies.

Before you clear `mac_hosts`, or take a Mac out of it, wait until no scene is open there
(Settings → Plugins → Check says `0 of 6 scenes`). The plugin cannot reach the scenes of
a Mac it does not know any more, so they end without a last save.

### The bundle

On an Apple silicon Mac with the Xcode command line tools:

```sh
host/build.sh   # → dist/bxblender/
```

It holds Blender and MCP for Blender in the versions of `template/template.mjs`, the
scene's files and the host service. Copy it to the Mac that will run the scenes, e.g.
to `/opt/bxblender/app`. The plugin and the host compare their versions: after a plugin
update with another Blender, scenes open in the cloud until the Mac has the new bundle.

### The user and the firewall

- **A user of its own.** Run the host as a hidden user without a password, a home
  folder or admin rights (`_bxblender` below). It writes to `scenes_dir`, the log and,
  per scene, two folders `bxblender-…` under `/var/folders`, where macOS keeps the caches
  and temporary files of every user; they go with the scene. The bundle and the settings
  belong to root, and it may only read them.
- **The network.** A scene reaches its own three ports and nothing else: the macOS
  sandbox closes all the rest. It cannot tell the home network from the internet, and
  the packet filter, which can, lets a part of a user's connections through (about every
  tenth in our tests). So the internet needs `web_proxy`: an HTTP proxy on this Mac, run
  by another user, that refuses private addresses with 403, also when a name points to
  one. Scenes find it in `https_proxy` and `http_proxy`, which curl and Python's libraries
  follow; anything but HTTP and HTTPS has no way out. Without `web_proxy` scenes have no
  internet.
- **The firewall** keeps other users of the Mac and other devices away from the scenes'
  ports, which run code without asking for a key. Rules for `pf`, loaded at every start
  of the Mac. The first two are a second layer for what the sandbox closes:

  ```
  table <local> const { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, \
    169.254.0.0/16, 224.0.0.0/4, 255.255.255.255, fc00::/7, fe80::/10, ff00::/8 }
  block return out quick proto tcp from any to <local> flags S/SA user _bxblender
  block return out quick proto udp from any to <local> user _bxblender
  block return out quick on lo0 proto tcp from any to any port 18800:18899 flags S/SA user != _bxblender
  block return in quick on ! lo0 proto { tcp, udp } from any to any port 18800:18899
  ```

- **`lan_probe` proves that it works.** At its start and every hour the host tries
  these addresses from inside a scene's sandbox, each one hundreds of times, and asks the
  web proxy for them. An address that opens closes all scenes. An answer that proves
  nothing, such as a web proxy that does not run, means no new scenes. So name devices at
  home, by IP and port, one in every network this Mac is in (the router, for example).
  An empty list means no scenes.

### The host

```sh
app=/opt/bxblender/app
$app/Blender.app/Contents/Resources/5.3/python/bin/python3.13 $app/host/bxhost.py /opt/bxblender/etc/host.json
```

Start it with launchd as that user (a LaunchDaemon needs nobody logged in). The first
start, and the first one after an update of Blender or macOS, compiles Metal kernels
for about 6 min before scenes open.

```json
{
  "listen": "192.0.2.10",
  "tokens": { "team-a": "<SHA-256 of the key, 64 hex digits>" },
  "lan_probe": ["192.0.2.1:80"],
  "web_proxy": "127.0.0.1:18443",
  "log_file": "/opt/bxblender/log/host.log"
}
```

| Key | Default | |
|---|---|---|
| `listen`, `port` | —, 8790 | The address of the service. It speaks plain HTTP: listen in a VPN or behind a TLS proxy, not on the open network |
| `tokens` | — | Name → SHA-256 of a key. One key per Bridex instance, which sees only its own scenes |
| `lan_probe` | none | See above |
| `web_proxy` | none | `127.0.0.1:<port>` of the proxy for the internet, see above |
| `app_dir`, `scenes_dir` | `/opt/bxblender/app`, `/opt/bxblender/scenes` | The bundle; the scenes' folders and the compiled kernels |
| `log_file` | stdout | Five files of 10 MB |
| `ports_from` | 18800 | The scenes take local ports from here on, up to 6 × `max_scenes` |
| `proxy_timeout_s` | 180 | The longest wait for an answer of a scene; keep it above the plugin's `sync_s` |

Make a key with `openssl rand -hex 32`, its digest with `printf %s "$KEY" | shasum -a 256`,
and give the key itself to the plugin:

```yaml
mac_hosts:
  - id: mac-1
    url: http://192.0.2.10:8790
    token: ${BLENDER_MAC_KEY}
```

Settings → Plugins → Check says for every Mac whether it is ready, or why not.

### Limits

They are keys of the same JSON file. A new scene is refused, and opens elsewhere, at:

| Key | Default | |
|---|---|---|
| `max_scenes` | 6 | open scenes |
| `max_jobs` | 3 | running jobs; a live call counts after `long_call_s` (30) |
| `min_free_open_pct` | 20 | less free memory, % |
| `min_disk_gb` | 50 | less free disk space |

An open scene is closed to protect the rest of the Mac. The plugin gets `evict_grace_s`
(120) to save it:

| Key | Default | |
|---|---|---|
| `scene_max_gb` | 16 | the scene takes more memory |
| `evict_below_pct` | 10 | less free memory, %: the largest scene goes, one after another until `evict_until_pct` (20) is free. Below `evict_now_pct` (5) at once: the last save on schedule is what remains |
| `evict_disk_gb` | 25 | less free disk space: the scene with the largest folder goes |

### Protocol

Every request carries `Authorization: Bearer <key>`.

| Request | Answer |
|---|---|
| `GET /health` | `{ok, protocol, blender, mcp, scenes, max_scenes, jobs, cpu_renders, accepting, reason}`; `cpu_renders` should stay 0 |
| `POST /scenes` `{timeout, protocol, blender, mcp}` | `{id, expires_at}`; 503 `{reason}`: no room; 409 `{reason}`: other versions |
| `GET /scenes/<id>` | `{id, status, reason, expires_at}`; status `closing`: save it now |
| `POST /scenes/<id>/timeout` `{timeout}` | the same; the scene lives that many seconds from now |
| `DELETE /scenes/<id>` | `{ok}`, when its processes and folder are gone |
| `* /scenes/<id>/api/…`, `/scenes/<id>/mcp` | the scene's job and file API, and its MCP server |

A closed scene answers 410 `{reason}` for a day, an unknown one 404. When the Blender of a
scene crashes, the host closes the scene within seconds with the reason `Blender stopped`.

### What is different in a scene on a Mac

- `/work` and `/tmp` are the scene's own folders for Blender and its Python only.
  `/bin/sh`, `cp` and other system programs do not see them.
- No Linux programs, no shared memory (`multiprocessing.shared_memory`), no symlinks,
  no files named `Info.plist`.
- Bakes run on the device the script asks for (`scene.cycles.device = "GPU"`).
- Nothing limits how much of the GPU one scene takes.
- **The isolation is weaker than a virtual machine**, which every sandbox at E2B is.
  Give keys only to your own instances.
- It relies on parts of macOS that Apple does not document. Run the tests of `host/`
  with the bundle after every macOS update, before you trust the Mac again.

## Tests

```sh
npm test                                      # the plugin
python3 -m unittest host/tests/test_*.py      # the host, without Blender

# all of the host, on a Mac with the bundle
app=$PWD/dist/bxblender
BX_TEST_APP=$app BX_TEST_BLENDER=$app/Blender.app/Contents/MacOS/Blender \
  BX_TEST_PYTHON=$app/Blender.app/Contents/Resources/5.3/python/bin/python3.13 \
  python3 -m unittest host/tests/test_*.py
```
