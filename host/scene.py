"""Scenes on this Mac: each one is a headless Blender, its job and file API and its MCP
server in a macOS sandbox (Seatbelt), with folders of its own that it sees as /work and /tmp.

What belongs to a scene:

    <scenes_dir>/<id>/                      work (= /work), tmp (= /tmp), home, state and the logs
    /var/folders/../C/bxblender-<hash>/     what macOS caches per user, here per scene
    /var/folders/../T/bxblender-<hash>/     temporary files of the system's libraries

Compiled Metal kernels lie in home/.cache and in the first of the two. Compiling them takes minutes, so
warm_up() does it once, outside any scene, and every scene starts with its own
copy-on-write clone: fast, and what a scene writes there reaches no other scene.

Seatbelt knows only "this Mac" and "the rest" of the network, and the packet filter of macOS,
which could tell the home network from the internet, lets a part of a user's connections
through. So a scene reaches its own ports and nothing else. For the internet there is web_proxy,
"127.0.0.1:18443": an HTTP proxy on this Mac that refuses private addresses. MacProbe checks both
with the addresses of lan_probe, as "192.0.2.1:80".

Settings: app_dir, scenes_dir, lan_probe, web_proxy, config_file (added by bxhost.main).
"""
import ctypes
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger("bxhost.scene")

LOCAL = "127.0.0.1"
APP_DIR, SCENES_DIR = "/opt/bxblender/app", "/opt/bxblender/scenes"
START_S = 30  # until a scene is ready
KILL_S = 5
REMOVE_S = 60
COPY_S = 20
MEASURE_S = 20  # the size of a scene's folder
TOOL_S = 10  # a small system command
WARM_UP_S = 1800  # it takes about 6 minutes on an M5 Pro
PROBE_CONNECT_S = 3
PROBE_ATTEMPTS = 300  # for every address: a filter may leak only now and then
PROBE_S = 30
CACHE_SETS = 6  # Blenders of one scene that find their kernels at the same time
MAX_COUNTER = 1 << 20  # bytes of a scene's cpu_renders that are looked at

NAME = re.compile(r"[a-z0-9_-]{1,60}")  # of a scene: part of paths and of the profile
SCENE, PROBE, WARM = "mac-", "probe-", "warm-"  # how folders in scenes_dir begin
WARM_RUN = "warming"
MARK = "org.bxblender.scene."  # see belongs()

METAL = "import bx_gpu; bx_gpu.metal()"

# Everything Cycles compiles separately: plain, motion blur, and both again with ray tracing nodes,
# hair, volume and a shadow catcher. Then EEVEE's own shaders. The simple pictures are real ones,
# because Cycles goes on compiling while it renders. The full scene is heavy, so its are tiny.
WARM_SCRIPT = METAL + """
import bpy, time
s = bpy.context.scene
s.render.engine = "CYCLES"
def render(what, size, samples):
    s.render.resolution_x, s.render.resolution_y, s.render.resolution_percentage = *size, 100
    s.cycles.samples = samples
    t = time.time()
    bpy.ops.render.render()
    print("WARM", what, round(time.time() - t), "s", flush=True)
cube = bpy.data.objects["Cube"]
cube.keyframe_insert("location", frame=1)
cube.location.x += 1
cube.keyframe_insert("location", frame=3)
s.frame_set(2)
def both(what, *how):
    for s.render.use_motion_blur in (False, True):
        render(what + (", motion blur" if s.render.use_motion_blur else ""), *how)
both("simple scene", (1280, 720), 64)
tree = cube.data.materials[0].node_tree
bsdf, out = tree.nodes["Principled BSDF"], tree.nodes["Material Output"]
for name in ("Subsurface Weight", "Transmission Weight", "Coat Weight"):
    bsdf.inputs[name].default_value = 0.5
def link(kind, target):
    tree.links.new(tree.nodes.new(kind).outputs[0], target)
link("ShaderNodeAmbientOcclusion", bsdf.inputs["Base Color"])
link("ShaderNodeBevel", bsdf.inputs["Normal"])
link("ShaderNodeVolumePrincipled", out.inputs["Volume"])
cube.modifiers.new("hair", "PARTICLE_SYSTEM")
cube.particle_systems[0].settings.type = "HAIR"
bpy.ops.mesh.primitive_plane_add(size=9)
bpy.context.object.is_shadow_catcher = True
both("full scene", (64, 64), 1)
s.render.engine = "BLENDER_EEVEE"
render("EEVEE", (640, 360), 1)
"""

PROFILE = r"""(version 1)
(allow default)

; Files. Closed: homes, other disks, everybody's temporary files, other scenes, the host's settings.
(deny file-read* (subpath "/Users") (subpath "/Volumes") (subpath "/opt")
    (subpath "/private/tmp") (subpath "/private/var/tmp") (subpath "/private/var/folders"))
(deny file-write*)
; Open again, wherever they lie: the bundle and the scene's own folders.
(allow file-read* (subpath {app}))
(allow file-read* file-write* {own})
; but not these folders themselves: macOS would make a new T/.. that nobody can remove
(deny file-write-unlink {tops})
; realpath() looks at each folder on the way there. Their contents stay hidden.
(allow file-read-metadata {parents})
; programs send their output there
(allow file-write-data (literal "/dev/null"))
; The kernel mounts network drives, past the firewall rule for this user. An ACL could keep
; the host from removing the folder.
(deny file-mount file-mount-update file-unmount file-write-acl)

; Network. Only the scene's own three ports and the web proxy, which looks up names, too.
; Unix sockets are closed as well: daemons like Docker or Tailscale connect anywhere for who asks.
(deny network-outbound)
(allow network-outbound {remote} {own})
(deny network-bind network-inbound)
(allow network-bind network-inbound {local} {own})

; Other processes: no signals, no debugging. Inside the scene both are normal.
(deny signal process-info* mach-task-name mach-priv-task-port)
(allow signal process-info* mach-task-name (target same-sandbox))
; Shared memory would reach other scenes and outlive this one. The one name is read by libc.
(deny ipc-sysv* ipc-posix-shm*)
(allow ipc-posix-shm-read* (ipc-posix-name "apple.shm.notification_center"))

; Daemons work outside of this sandbox for whoever asks: only those without which Blender stops.
(deny job-creation lsopen appleevent-send device-camera device-microphone)
(deny mach-lookup (with no-log))
(allow mach-lookup
    (xpc-service-name "com.apple.MTLCompilerService") ; compiles Metal shaders
    (global-name "com.apple.bsd.dirhelper") ; finds the folders in /var/folders
    (global-name "com.apple.coreservices.launchservicesd") ; EEVEE registers as an application
    (global-name "com.apple.system.notification_center")
    (global-name "com.apple.system.opendirectoryd.libinfo") ; the user's name and groups
    (global-name "com.apple.system.opendirectoryd.membership")
    (global-name {name})) ; no such service: the host recognizes the scene's processes by it
; macOS starts a service, outside of the sandbox, from any bundle a program points at, also one
; that calls itself MTLCompilerService. So no bundle: no Info.plist (the end of the name is open
; because the disk takes some other letters for s and t), and no way to it by a link or a clone.
(deny file-write* (regex #"/[iI][nN][fF][oO]([-.][^/]*)?\.[pP][lL][iI][^/]*$") (regex #"\.[xX][pP][cC](/|$)"))
(deny file-write-create (vnode-type SYMLINK))
(deny file-clone)
"""


def quoted(text) -> str:
    """A string of the profile language."""
    text = str(text)
    if not text.isprintable():
        raise ValueError(f"cannot be in a sandbox profile: {text!r}")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def suffix(name: str) -> str:
    """For DIRHELPER_USER_DIR_SUFFIX. The same length for all: kernels cached under a path of
    another length are partly made again, 5 s in every new scene (measured on macOS 27.0)."""
    return "bxblender-" + hashlib.sha256(name.encode()).hexdigest()[:16]


def user_dirs(name: str) -> tuple[Path, Path]:
    """The cache and the temporary folder that macOS gives the processes of a scene."""
    cache, temporary = 65538, 65537  # _CS_DARWIN_USER_CACHE_DIR, _CS_DARWIN_USER_TEMP_DIR
    return Path(os.confstr(cache)).resolve() / suffix(name), Path(os.confstr(temporary)).resolve() / suffix(name)


def profile(scene_dir: Path, app_dir: Path, ports: tuple[int, int, int], web_port: int | None) -> str:
    """The sandbox of a scene. Rules match real paths, so links are resolved here."""
    scene, app = Path(scene_dir).resolve(), Path(app_dir).resolve()
    own = (scene, *user_dirs(scene.name))
    local = [quoted(f"localhost:{port}") for port in ports]
    remote = local + ([quoted(f"localhost:{web_port}")] if web_port else [])
    return PROFILE.format(
        app=quoted(app),
        own=" ".join(f"(subpath {quoted(p)})" for p in own),
        tops=" ".join(f"(literal {quoted(p)})" for p in own),
        parents=" ".join(sorted({f"(literal {quoted(p)})" for path in (app, *own) for p in path.parents})),
        remote=" ".join(f"(remote ip {p})" for p in remote),
        local=" ".join(f"(local ip {p})" for p in local),
        name=quoted(MARK + scene.name))


# -- processes

libc = ctypes.CDLL(None)
libc.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]  # the rest is variadic
libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
PROC_UID_ONLY = 4
GLOBAL_NAME, NO_REPORT = 2, 0x40000000  # sandbox_check: what kind of name, nothing in the system log


class Usage(ctypes.Structure):  # rusage_info_v0
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("times_and_counts", ctypes.c_uint64 * 5),
                ("wired", ctypes.c_uint64), ("resident", ctypes.c_uint64), ("phys_footprint", ctypes.c_uint64),
                ("start", ctypes.c_uint64), ("exit", ctypes.c_uint64)]


def own_pids() -> set[int]:
    """All processes of the user the host runs as."""
    room = libc.proc_listpids(PROC_UID_ONLY, os.getuid(), None, 0) // 4 + 1000
    pids = (ctypes.c_int * room)()
    count = libc.proc_listpids(PROC_UID_ONLY, os.getuid(), pids, ctypes.sizeof(pids)) // 4
    return {pid for pid in pids[:count] if pid}


def belongs(pid: int, name: str) -> bool:
    """Is this process in the sandbox of that scene?

    A process cannot leave its sandbox, whatever else it changes: its group, its parent, its
    program. And only the profile of a scene closes all names under MARK but its own.
    """
    def closed(service: str) -> bool:
        return libc.sandbox_check(pid, b"mach-lookup", GLOBAL_NAME | NO_REPORT, ctypes.c_char_p((MARK + service).encode())) == 1
    return closed("") and not closed(name)


def processes(name: str) -> list[int]:
    """The processes of a scene. An empty list is certain: a child that appears while we look
    is looked at too, even when its parent has already ended."""
    seen = set()
    while new := own_pids() - seen:
        if found := [pid for pid in new if belongs(pid, name)]:
            return found
        seen |= new
    return []


def kill_all(name: str) -> None:
    """Freezes the processes first and kills them when none is left moving: killing at once would
    make room for the next children of a script that starts them without end."""
    end = time.monotonic() + KILL_S
    frozen = set()
    while pids := processes(name):
        if time.monotonic() > end:
            raise RuntimeError(f"{len(pids)} processes do not stop")
        moving = set(pids) - frozen
        for pid in moving or pids:
            try:
                os.kill(pid, signal.SIGSTOP if moving else signal.SIGKILL)
            except ProcessLookupError:
                pass
        frozen |= moving
        if not moving:
            time.sleep(0.01)


def footprint(pid: int) -> int:
    usage = Usage()
    return usage.phys_footprint if libc.proc_pid_rusage(pid, 0, ctypes.byref(usage)) == 0 else 0  # it ended


# -- files

def tool(*command, timeout: float = TOOL_S) -> str:
    done = subprocess.run([str(c) for c in command], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        raise RuntimeError(f"{command[0]} failed: {done.stderr.strip()[-200:]}")
    return done.stdout


def clone(source: Path, target: Path, timeout: float = COPY_S) -> None:
    tool("/bin/cp", "-cRp", source, target, timeout=max(0, timeout))


def holds_kernels(copy: Path) -> bool:
    return all(any(p.is_file() for p in (copy / part).rglob("*")) for part in ("metal", "cache"))


def add_sets(metal: Path) -> None:
    """A running Blender keeps libraries.* and functions.* to itself. The next one takes libraries1.*
    and so on, and would compile for 10 s when they are empty."""
    for file in [*metal.rglob("libraries.*"), *metal.rglob("functions.*")]:
        for n in range(1, CACHE_SETS):
            clone(file, file.with_name(f"{file.stem}{n}{file.suffix}"))


def remove(folder: Path) -> None:
    """Also what a script has locked with flags and modes; each round opens one more level."""
    end = time.monotonic() + REMOVE_S
    while os.path.lexists(folder):
        quietly = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        left = end - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"{folder} cannot be removed")
        if subprocess.run(["/bin/rm", "-rf", str(folder)], timeout=left, **quietly).returncode:
            if os.lstat(folder).st_flags & stat.SF_NOUNLINK and not os.listdir(folder):
                return  # an empty folder that macOS made itself and protects from everybody
            subprocess.run(["/usr/bin/chflags", "-R", "0", str(folder)], timeout=left, **quietly)
            subprocess.run(["/bin/chmod", "-R", "u+rwx", str(folder)], timeout=left, **quietly)


def lines_in(file: Path) -> int:
    """The file is the scene's: it may be anything, also a pipe that nobody writes to."""
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return 0
    try:
        return os.read(fd, MAX_COUNTER).count(b"\n") if stat.S_ISREG(os.fstat(fd).st_mode) else 0
    finally:
        os.close(fd)


# -- what bxhost asks for

class Bundle:
    def __init__(self, config: dict):
        self.web_proxy = config.get("web_proxy")
        self.web_port = port_on_this_mac(self.web_proxy) if self.web_proxy else None
        self.app = Path(config.get("app_dir", APP_DIR)).resolve()
        self.scenes_dir = Path(config.get("scenes_dir", SCENES_DIR)).resolve()
        self.blender = self.app / "Blender.app/Contents/MacOS/Blender"
        self.python = next(self.app.glob("Blender.app/Contents/Resources/*/python/bin/python3.13"))

    def inside(self, name: str, ports: tuple[int, int, int], env: dict, *command) -> list[str]:
        """The command line that runs a command in the sandbox of a scene."""
        # env comes last: macOS drops DYLD_ variables when it starts a program of its own
        return ["/usr/bin/nice", "-n", "10",
                "/usr/bin/sandbox-exec", "-p", profile(self.scenes_dir / name, self.app, ports, self.web_port),
                "/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), *map(str, command)]


class SeatbeltLauncher(Bundle):
    def __init__(self, config: dict):
        super().__init__(config)
        self.lock = threading.Lock()
        self.started: dict[str, list[subprocess.Popen]] = {}  # taken out by stop()
        self.counted: dict[str, int] = {}  # renders on the CPU, closed scenes too
        self.closing = False

    def start(self, scene_id: str, api_port: int, mcp_port: int, blender_port: int) -> None:
        end = time.monotonic() + START_S
        ports = (api_port, mcp_port, blender_port)
        ours: list[subprocess.Popen] = []
        with self.lock:
            self.started[scene_id] = ours
        env = self._folders(scene_id, self._warm_dir(), end)
        env |= {"BLENDER_HOST": LOCAL, "BRIDEX_BIND": LOCAL, "API_PORT": api_port, "MCP_PORT": mcp_port,
                "BLENDER_PORT": blender_port}
        template = self.app / "template"
        self._run(scene_id, ours, "blender", ports, env, self.blender, "-b", "--factory-startup",
                  "--python-expr", METAL, "--python", template / "headless.py")
        self._run(scene_id, ours, "api", ports, env, self.python, template / "bridex_api.py")
        self._run(scene_id, ours, "mcp", ports, env | {"PYTHONPATH": self.app / "lib"}, self.python, template / "serve.py")
        # an answer alone may come from another program on that port; then ours ends or never says so
        said = self.scenes_dir / scene_id / "blender.log"
        ready = {"blender": lambda: b"BlenderMCP listening on" in said.read_bytes(),
                 "api": lambda: answers(api_port), "mcp": lambda: answers(mcp_port)}
        while True:
            waiting = [name for name, is_ready in ready.items() if not is_ready()]
            if any(process.poll() is not None for process in ours):
                raise RuntimeError(f"a process of the scene ended: {self._last_words(scene_id)}")
            if not waiting:
                return
            if time.monotonic() > end:
                raise RuntimeError(f"not ready after {START_S} s: {', '.join(waiting)}")
            time.sleep(0.05)

    def stop(self, scene_id: str) -> None:
        self._end(scene_id, count=True)

    def _end(self, scene_id: str, count: bool) -> None:
        with self.lock:
            ours = self.started.pop(scene_id, [])  # from now on start() adds nothing
        for process in ours:
            process.kill()  # one that has not entered the sandbox yet is not found by it
        kill_all(self._checked(scene_id))
        for process in ours:
            process.wait(TOOL_S)
        if count:
            self._count(scene_id)
        # the folder in scenes_dir goes last: cleanup() finds a scene by it
        for folder in (*user_dirs(scene_id), self.scenes_dir / scene_id):
            remove(folder)

    def alive(self, scene_id: str) -> bool:
        with self.lock:
            ours = self.started.get(scene_id)
        return bool(ours) and ours[0].poll() is None  # start() begins with Blender

    def size_gb(self, scene_id: str) -> float:
        return sum(map(footprint, processes(scene_id))) / (1 << 30)

    def disk_gb(self, scene_id: str) -> float:
        """Its clones count in full, the same for every scene."""
        done = subprocess.run(["/usr/bin/du", "-skx", str(self.scenes_dir / scene_id), *map(str, user_dirs(scene_id))],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=MEASURE_S)
        # du leaves out what it cannot read or reach: modes, a path over PATH_MAX. The host then
        # counts the folder as the largest. Files that vanish while du runs are normal.
        if errors := [e for e in done.stderr.splitlines() if not e.endswith(": No such file or directory")]:
            raise RuntimeError(f"{scene_id}: folder not measured: {errors[-1].rpartition(': ')[2]}")
        return sum(int(line.split()[0]) for line in done.stdout.splitlines()) * 1024 / 1e9

    def cpu_renders(self) -> int:
        with self.lock:
            live = list(self.started)
        for scene_id in live:
            self._count(scene_id)
        return sum(self.counted.copy().values())

    def cleanup(self) -> None:
        for folder in self.scenes_dir.iterdir():
            if folder.name.startswith((SCENE, PROBE)):
                self._end(folder.name, count=False)  # the counter begins with this service

    def warm_up(self) -> None:
        """Compiles the Metal kernels, once for every version of the bundle and of macOS."""
        ready = self._warm_dir()
        for folder in self.scenes_dir.iterdir():
            if folder.name.startswith(WARM) and folder != ready:
                remove(folder)
        self.stop(WARM_RUN)
        if holds_kernels(ready):
            return
        remove(ready)
        t0 = time.monotonic()
        env = self._folders(WARM_RUN, None, t0 + COPY_S)
        ours: list[subprocess.Popen] = []
        with self.lock:
            if self.closing:
                return
            self.started[WARM_RUN] = ours
        try:
            self._run(WARM_RUN, ours, "blender", (1, 1, 1), env, self.blender, "-b", "--factory-startup",
                      "--python-exit-code", "1", "--python-expr", WARM_SCRIPT)
            if ours[0].wait(WARM_UP_S):
                raise RuntimeError(f"Blender could not warm up: {self._last_words(WARM_RUN)}")
            if lines_in(self.scenes_dir / WARM_RUN / "state/cpu_renders"):
                raise RuntimeError("Blender renders on the CPU: no Metal device")
            new = self.scenes_dir / f"{WARM}new"
            new.mkdir(0o700)
            clone(user_dirs(WARM_RUN)[0], new / "metal")
            clone(self.scenes_dir / WARM_RUN / "home/.cache", new / "cache")
            add_sets(new / "metal")
            if not holds_kernels(new):
                raise RuntimeError("Blender left no kernels in its cache")
            with self.lock:
                if self.started.get(WARM_RUN) is not ours:
                    raise RuntimeError("the warm-up was stopped")  # perhaps in the middle of a copy
                new.rename(ready)
        finally:
            self.stop(WARM_RUN)
        log.info("warmed up in %.0f s", time.monotonic() - t0)

    def close(self) -> None:
        """Ends a warm-up that still runs: nobody waits for it any more."""
        with self.lock:
            self.closing = True
        self.stop(WARM_RUN)

    # -- helpers

    @staticmethod
    def _checked(name: str) -> str:
        if not NAME.fullmatch(name):
            raise ValueError(f"not the name of a scene: {name!r}")
        return name

    def _warm_dir(self) -> Path:
        # the kernels depend on Blender and on the compiler, which comes with macOS
        about = (self.app / "versions.json").read_text() + os.uname().version + WARM_SCRIPT + str(CACHE_SETS)
        return self.scenes_dir / (WARM + hashlib.sha256(about.encode()).hexdigest()[:12])

    def _folders(self, name: str, warm: Path | None, end: float) -> dict:
        """Makes the folders of a scene. The answer is the environment they are used with."""
        scene = self.scenes_dir / self._checked(name)
        scene.mkdir(0o700)
        for folder in user_dirs(name):
            folder.mkdir(0o700, exist_ok=True)  # see remove()
        for folder in ("work", "home", "tmp", "state"):
            (scene / folder).mkdir()
        if warm and warm.exists():
            metal = user_dirs(name)[0]
            metal.rmdir()
            clone(warm / "metal", metal, end - time.monotonic())
            clone(warm / "cache", scene / "home/.cache", end - time.monotonic())
        return {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": 1,
            "HOME": scene / "home", "TMPDIR": scene / "tmp", "DIRHELPER_USER_DIR_SUFFIX": suffix(name),
            "SSL_CERT_FILE": self.app / "lib/certifi/cacert.pem",  # Blender's Python on a Mac knows no certificates
            "DYLD_INSERT_LIBRARIES": self.app / "bxwork.dylib", "BX_WORK": scene / "work",
            "BX_TMP": scene / "tmp", "BX_STATE": scene / "state",
            "BRIDEX_WORK": "/work", "BRIDEX_BLENDER_ARGS": json.dumps(["--python-expr", METAL]),
            "BLENDER_BIN": self.blender, "BLENDER_USER_RESOURCES": scene / "home/blender",
            "BLENDER_SYSTEM_SCRIPTS": self.app,  # startup/bx_gpu.py
            "BLENDER_MCP_ADDON": self.app / "lib/blender_mcp/bundled/addon.py",
            # Fewer paths at once for Cycles on the GPU, or a healthy job passes scene_max_gb. Two jobs,
            # each with factor 1 and then 0.5: the first took 13.4 GB and 55 s, then under 6 GB and 48 s;
            # the second 10.8 GB and 47 s, then 7.5 GB and 38 s.
            "CYCLES_CONCURRENT_STATES_FACTOR": 0.5,
            **self._web(),
        }

    def _web(self) -> dict:
        """curl and Python's libraries find the web proxy here; some read only the small letters."""
        if not self.web_proxy:
            return {}
        names = {"http_proxy": f"http://{self.web_proxy}", "https_proxy": f"http://{self.web_proxy}", "no_proxy": f"{LOCAL},localhost"}
        return names | {name.upper(): value for name, value in names.items()}

    def _run(self, name: str, ours: list, what: str, ports: tuple[int, int, int], env: dict, *command) -> None:
        line = self.inside(name, ports, env, *command)
        scene = self.scenes_dir / name
        with self.lock:
            if self.started.get(name) is not ours:
                raise RuntimeError("the scene was stopped while it started")
            with open(scene / f"{what}.log", "wb") as out:
                ours.append(subprocess.Popen(line, cwd=scene / "work", stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT, start_new_session=True))

    def _last_words(self, name: str) -> str:
        """The ends of the logs. Only for a scene that has not run anybody's code yet."""
        logs = sorted((self.scenes_dir / name).glob("*.log"))
        return " | ".join(f"{p.stem}: {p.read_text(errors='replace')[-300:].strip()}" for p in logs)

    def _count(self, scene_id: str) -> None:
        renders = lines_in(self.scenes_dir / scene_id / "state/cpu_renders")
        self.counted[scene_id] = max(renders, self.counted.get(scene_id, 0))


def answers(port: int) -> bool:
    try:
        socket.create_connection((LOCAL, port), 1).close()
        return True
    except OSError:
        return False


def address_and_port(text: str) -> tuple[str, int]:
    """"192.0.2.1:80" or "[2001:db8::1]:80"."""
    host, _, port = text.rpartition(":")
    if not 0 < int(port) < 65536:
        raise ValueError(f"not a port: {text}")
    return str(ipaddress.ip_address(host.strip("[]"))), int(port)


def port_on_this_mac(text: str) -> int:
    host, _, port = text.rpartition(":")
    if host != LOCAL or not port.isdecimal():
        raise ValueError(f'web_proxy: {text} is not "{LOCAL}:<port>"')
    return int(port)


# Runs in the sandbox. Prints how the attempts ended: "open", the name of the error, or what the web
# proxy answered instead of 200.
PROBE_SCRIPT = """
import errno, http.client, json, os, socket, sys
want = json.loads(sys.argv[1])
def attempt(action):
    try:
        return action() or "open"
    except TimeoutError:
        return "timeout"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e))
    except Exception as e:
        return type(e).__name__
def connect(host, port):
    socket.create_connection((host, port), want["timeout"]).close()
def again_and_again(host, port):
    for _ in range(want["attempts"]):
        if (how := attempt(lambda: connect(host, port))) != "EPERM":
            break
    return how
def through_web_proxy(host, port):
    web = http.client.HTTPConnection(*want["web"], timeout=want["timeout"])
    web.request("CONNECT", f"[{host}]:{port}" if ":" in host else f"{host}:{port}")
    status = web.getresponse().status
    return None if status == 200 else str(status)
direct = [[f"{host} port {port}", again_and_again(host, port)] for host, port in want["addresses"]]
direct += [["the settings of the host", attempt(lambda: open(want["config"]).close())],
           ["the folders of other scenes", attempt(lambda: os.listdir(want["scenes"]) and None)]]
web = [[f"{host} port {port} through the web proxy", attempt(lambda: through_web_proxy(host, port))]
       for host, port in want["addresses"] if want["web"]]
print(json.dumps([direct, web]))
"""


def verdict(direct: list, web: list) -> str | None:
    """What the outcomes prove: a hole (the answer), isolation (None), or nothing (an exception).

    Only the sandbox's own error proves that it closes something: a refusal comes from the packet
    filter or from the device. The web proxy must refuse an address (403) and not try to reach it.
    """
    if got := [what for what, how in (*direct, *web) if how == "open"]:
        return f"a scene reaches {', '.join(got)}"
    closed = [(d, errno.errorcode[errno.EPERM]) for d in direct] + [(w, "403") for w in web]
    if unproved := [f"{what}: {how}" for (what, how), expected in closed if how != expected]:
        raise RuntimeError(", ".join(unproved))
    return None


class MacProbe(Bundle):
    def __init__(self, config: dict):
        super().__init__(config)
        self.addresses = config.get("lan_probe") or []
        self.config_file = config.get("config_file", "/opt/bxblender/etc/host.json")

    def free_pct(self) -> float:
        out = tool("/usr/bin/memory_pressure", "-Q")
        return float(re.search(r"free percentage: *([0-9.]+)%", out)[1])

    def disk_gb(self) -> float:
        return shutil.disk_usage(self.scenes_dir).free / 1e9

    def isolation_problem(self) -> str | None:
        """What a scene reaches although it must not. Not finding out is an exception."""
        if not self.addresses:
            raise ValueError("lan_probe is empty")
        addresses = [address_and_port(text) for text in self.addresses]
        os.stat(self.config_file)
        folder = Path(tempfile.mkdtemp(prefix=PROBE, dir=self.scenes_dir))
        try:
            want = {"addresses": addresses, "timeout": PROBE_CONNECT_S, "attempts": PROBE_ATTEMPTS,
                    "web": [LOCAL, self.web_port] if self.web_port else None, "config": str(self.config_file),
                    "scenes": str(self.scenes_dir)}
            done = subprocess.run(
                self.inside(folder.name, (1, 1, 1), {}, self.python, "-I", "-c", PROBE_SCRIPT, json.dumps(want)),
                cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PROBE_S)
            if done.returncode:
                raise RuntimeError(f"the probe did not run: {done.stderr.strip()[-200:]}")
            return verdict(*json.loads(done.stdout))
        finally:
            remove(folder)
