"""The Blender host: opens isolated Blender scenes on this Mac for several plugin
Instances and passes their requests on.

    python3 bxhost.py /opt/bxblender/etc/host.json

Every request needs "Authorization: Bearer <key>". An Instance sees only its own scenes.

  GET    /health                 versions, load, and whether a new scene may open
  POST   /scenes                 {timeout, protocol, blender, mcp} -> {id, expires_at}
  GET    /scenes/<id>            {id, status: up|closing, reason, expires_at}
  POST   /scenes/<id>/timeout    {timeout}: seconds from now, the same answer
  DELETE /scenes/<id>            stops the scene and removes its folder
  *      /scenes/<id>/api/...    template/bridex_api.py of the scene
  *      /scenes/<id>/mcp        MCP for Blender of the scene

503 {reason}: no room. 409 {reason}: other versions. 410 {reason}: the scene was closed
within the last day. Times are Unix seconds. Standard library only.
"""
import errno
import hashlib
import hmac
import http.client
import json
import logging
import logging.handlers
import math
import re
import resource
import secrets
import signal
import socket
import socketserver
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple, Protocol

if __package__:
    from .limits import Limits, busy_jobs, disk_is_low, evictions, refuse_reason
else:  # run as a script
    from limits import Limits, busy_jobs, disk_is_low, evictions, refuse_reason

log = logging.getLogger("bxhost")

LOCAL = "127.0.0.1"
DAY_S = 24 * 3600
TICK_S = 5
ISOLATION_EVERY_S = 3600
ISOLATION_RETRY_S = 60  # while there is a problem
WARM_UP_RETRY_S = 300
CHECK_TIMEOUT_S = 2  # for a scene to answer /health or /jobs
SILENT_CHECKS = 3  # unanswered checks in a row that mean the scene's API stopped
# the host itself is short of something: says nothing about the scene
LOCAL_SHORTAGE = {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.EADDRNOTAVAIL}
STOP_TRIES = 3
STOP_RETRY_S = 1
FOLDERS_WAIT_S = 30  # for the sizes of the scenes' folders
STOP_WAIT_S = 10  # the check loop goes on after this, the stop too
SHUTDOWN_WAIT_S = 15  # must be shorter than ExitTimeOut in the plist of the service: then launchd kills it
CLIENT_TIMEOUT_S = 60  # a client that neither sends nor takes data
DRAIN_S = 30  # reading the rest of a body after the answer
# connections: a peer without a key must not use up the files and threads of the service
MAX_CONNECTIONS = 512
MAX_STRANGERS = 64  # connections that have not shown a key yet
KEY_WAIT_S = 10  # from connecting to a valid key
STRANGER_DRAIN_S = 1
MAX_FILES = 4096
LOG_BYTES, LOG_FILES = 10 << 20, 5
BUFFER = 64 * 1024
MAX_JSON = 64 * 1024
MAX_JOBS_JSON = 8 << 20

LIVE = ("up", "closing")
SCENE_PATH = re.compile(r"/scenes/(mac-[0-9a-f]{12})(/.*)?")
# plain names only: no "..", no empty parts, nothing percent-encoded
API_PATH = re.compile(r"/api((?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)+)")
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
              "trailer", "transfer-encoding", "upgrade"}


class Launcher(Protocol):
    """Starts and stops the processes of scenes. Called from several threads at once."""

    # waits until the scene is ready, up to 30 s
    def start(self, scene_id: str, api_port: int, mcp_port: int, blender_port: int) -> None: ...
    def stop(self, scene_id: str) -> None: ...  # processes and folder; may come again, and while start() still waits
    def alive(self, scene_id: str) -> bool: ...  # does the live Blender of an open scene still run
    def size_gb(self, scene_id: str) -> float: ...
    def disk_gb(self, scene_id: str) -> float: ...  # its folder; asked only when the disk is low
    def cpu_renders(self) -> int: ...  # by all scenes since the service started
    def cleanup(self) -> None: ...  # what the last run left behind
    def warm_up(self) -> None: ...  # what no scene has to repeat; may take minutes, no scene opens before its end
    def close(self) -> None: ...  # ends a warm_up() that still runs


class Probe(Protocol):
    def free_pct(self) -> float: ...
    def disk_gb(self) -> float: ...
    # what a scene reaches although it must not; an exception when that could not be found out.
    # Asked at start, then hourly, or every minute while there is a problem
    def isolation_problem(self) -> str | None: ...


class Answer(Exception):
    """An answer other than 200."""

    def __init__(self, status: int, **body):
        super().__init__(status)
        self.status, self.body = status, body


class ClientGone(ConnectionError):
    pass


@dataclass(eq=False)
class Scene:
    id: str
    owner: str
    ports: tuple[int, int, int]  # API, MCP, Blender
    status: str = "starting"  # starting -> up -> closing -> stopping; stopping still holds the place
    reason: str | None = None  # why it is closing
    expires_at: float = math.inf
    close_at: float = math.inf  # end of the time to save
    in_flight: int = 0
    jobs: int = 0
    silent: int = 0  # unanswered checks in a row
    checking: bool = False
    stop_lock: threading.Lock = field(default_factory=threading.Lock)  # one stop() at a time
    stop_failure: str | None = None
    stuck_from: float = math.inf  # a stop that failed or takes too long: its memory does not come back soon

    @property
    def ends_at(self) -> float:
        return min(self.expires_at, self.close_at)

    def view(self) -> dict:
        return {"id": self.id, "status": self.status, "reason": self.reason, "expires_at": int(self.ends_at)}


class Closed(NamedTuple):
    owner: str
    reason: str
    at: float


def one_line(text) -> str:
    return " ".join(str(text).split())[:200]


def in_parallel(work, items, wait_s: float) -> None:
    """Runs work(item) for all items at once and waits for them, but not longer than wait_s."""
    threads = [threading.Thread(target=work, args=(item,), daemon=True) for item in items]
    for t in threads:
        t.start()
    end = time.monotonic() + wait_s
    for t in threads:
        t.join(max(0, end - time.monotonic()))


def lifetime(body: dict) -> float:
    seconds = body.get("timeout")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= DAY_S:
        raise Answer(400, error=f"timeout must be a number of seconds up to {DAY_S}")
    return seconds


class Host:
    """The scenes and the rules. The lock is never held while something slow runs."""

    def __init__(self, config: dict, launcher: Launcher, probe: Probe, clock=time.time):
        self.launcher, self.probe, self.clock = launcher, probe, clock
        self.limits = Limits(**{f.name: config[f.name] for f in fields(Limits) if f.name in config})
        self.address = (config["listen"], config.get("port", 8790))
        self.proxy_timeout_s = config.get("proxy_timeout_s", 180)
        self.ports_from = config.get("ports_from", 18800)
        self.tokens = {}
        for name, digest in config["tokens"].items():
            if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise ValueError(f"the token of {name} is not a SHA-256 in hex")
            self.tokens[name] = bytes.fromhex(digest)
        versions = json.loads((Path(config.get("app_dir", "/opt/bxblender/app")) / "versions.json").read_text())
        self.versions = {name: versions[name] for name in ("protocol", "blender", "mcp")}

        self.lock = threading.Lock()
        self.scenes: dict[str, Scene] = {}  # every scene that holds a place
        self.closed: dict[str, Closed] = {}
        self.clean = self.recovering = self.shutting_down = False
        self.problem: str | None = "the isolation check has not run yet"
        self.hole = False  # the problem is a proven one
        self.warming: str | None = None  # why scenes still wait for warm_up()
        # measured by tick(), so that no request waits for them
        self.free_pct: float | None = None
        self.disk_gb: float | None = None
        self.cpu_renders = 0
        self.failures: dict[str, str] = {}

    # -- the service

    def start(self, warm_up=None) -> None:
        self.server = Server(self.address, Handler, bind_and_activate=False)
        self.server.host = self
        # taken first: a second copy of the service must not clean up the scenes of the first
        self.server.server_bind()
        self.port = self.server.server_address[1]
        self.tick()
        self.check_isolation()
        if warm_up:
            self.warming = "the host is warming up"
            threading.Thread(target=self._warm_up, args=(warm_up,), daemon=True).start()
        self.server.server_activate()
        # it looks every 0.1 s whether shutdown() was called
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        log.info("listening on %s:%s", self.address[0], self.port)

    def run(self, stop: threading.Event) -> None:
        threading.Thread(target=self.watch_isolation, args=(stop,), daemon=True).start()
        while not stop.wait(TICK_S):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - the loop protects the Mac, it must go on
                log.error("check failed: %s: %s", type(e).__name__, one_line(e))
        self.shutdown()

    def _warm_up(self, work) -> None:
        while not self.shutting_down:
            try:
                work()
            except Exception as e:  # noqa: BLE001 - without it renders would be slow or on the CPU
                log.error("warming up failed: %s: %s", type(e).__name__, one_line(e))
                self.warming = "warming up failed, the host will try again"
                time.sleep(WARM_UP_RETRY_S)
            else:
                self.warming = None
                return

    def watch_isolation(self, stop: threading.Event) -> None:
        while not stop.wait(ISOLATION_RETRY_S if self.problem else ISOLATION_EVERY_S):
            self.check_isolation()

    def shutdown(self) -> None:
        with self.lock:
            self.shutting_down = True
            scenes = list(self.scenes.values())
            for scene in scenes:
                self._mark(scene, "the host was shut down")
        in_parallel(self._stop, scenes, SHUTDOWN_WAIT_S)
        self.server.shutdown()
        self.server.server_close()

    # -- what requests ask for

    def owner_of(self, authorization: str | None) -> str | None:
        scheme, _, key = (authorization or "").partition(" ")
        digest = hashlib.sha256(key.strip().encode("latin-1", "replace")).digest()
        owner = None
        for name, ours in self.tokens.items():
            if hmac.compare_digest(digest, ours):
                owner = name
        return owner if key and scheme.lower() == "bearer" else None

    def health(self) -> dict:
        with self.lock:
            reason = self._refusal()
            return {"ok": True, **self.versions, "scenes": len(self.scenes), "max_scenes": self.limits.max_scenes,
                    "jobs": self._jobs(), "cpu_renders": self.cpu_renders, "accepting": reason is None, "reason": reason}

    def open(self, owner: str, body: dict) -> dict:
        seconds = lifetime(body)
        for name, ours in self.versions.items():
            if body.get(name) != ours:
                raise self._refused(owner, 409, f"the host has {name} {ours}")
        with self.lock:
            reason = self._refusal()
            ports = None if reason else self._free_ports()
            if ports:
                scene = Scene(f"mac-{secrets.token_hex(6)}", owner, ports)
                self.scenes[scene.id] = scene
        if not ports:
            raise self._refused(owner, 503, reason or "no free ports")
        reason = "the host is shutting down"
        try:
            self.launcher.start(scene.id, *ports)
        except Exception as e:  # noqa: BLE001
            log.error("%s did not start: %s: %s", scene.id, type(e).__name__, one_line(e))
            reason = "Blender did not start"
        else:
            with self.lock:
                if scene.status == "starting":  # otherwise shutdown() came in between
                    scene.status, scene.expires_at = "up", self.clock() + seconds
                    log.info("opened %s for %s", scene.id, owner)
                    return {"id": scene.id, "expires_at": int(scene.expires_at)}
        with self.lock:
            self._mark(scene, reason)
        self._stop(scene)
        raise self._refused(owner, 503, reason)

    def view(self, owner: str, scene_id: str) -> dict:
        with self.lock:
            return self._find(owner, scene_id).view()

    def extend(self, owner: str, scene_id: str, body: dict) -> dict:
        with self.lock:
            scene = self._find(owner, scene_id)
            scene.expires_at = self.clock() + lifetime(body)
            return scene.view()

    def delete(self, owner: str, scene_id: str, reason: str = "deleted") -> None:
        with self.lock:
            closed = self.closed.get(scene_id)
            if closed and closed.owner == owner:
                return
            scene = self._find(owner, scene_id)
            self._mark(scene, reason)
        self._stop(scene)

    @contextmanager
    def using(self, owner: str, scene_id: str):
        with self.lock:
            scene = self._find(owner, scene_id)
            scene.in_flight += 1
        try:
            yield scene
        finally:
            with self.lock:
                scene.in_flight -= 1

    # -- checks

    def tick(self) -> None:
        """One round of checks."""
        if not self.clean:
            self.clean = self._ask("cleanup", lambda: self.launcher.cleanup() or True, False)
        now = self.clock()
        with self.lock:
            self.closed = {sid: c for sid, c in self.closed.items() if now - c.at <= DAY_S}
            due = [s for s in self.scenes.values()
                   if s.status in LIVE and now >= s.ends_at and self._mark(s, s.reason or "idle")]
            stuck = [s for s in self.scenes.values() if s.stop_failure and not s.stop_lock.locked()]
        in_parallel(self._stop, due, STOP_WAIT_S)
        in_parallel(self._try_stop, stuck, STOP_WAIT_S)
        self._check_memory()
        self._check_disk()
        self._close_exposed()
        self._check_scenes()
        self.cpu_renders = self._ask("counter of CPU renders", self.launcher.cpu_renders, self.cpu_renders)

    def check_isolation(self) -> None:
        try:
            problem = self.probe.isolation_problem()
            self.hole = bool(problem)
        except Exception as e:  # noqa: BLE001 - not a hole, but no proof that there is none
            problem, self.hole = f"isolation is not proved: {one_line(e)}", False
        if problem and problem != self.problem:
            log.error("no new scenes: %s", one_line(problem))
        self.problem = problem
        self._close_exposed()

    def _close_exposed(self) -> None:
        """Every tick, too: a scene may have been starting when the hole was found."""
        if self.hole:
            with self.lock:
                for scene in self.scenes.values():
                    self._close(scene, "isolation failed")

    def _check_disk(self) -> None:
        with self.lock:
            leaving, up = self._leaving(), [s for s in self.scenes.values() if s.status == "up"]
        if self.disk_gb is None or not up or not disk_is_low(self.disk_gb, leaving, self.limits):
            return
        # a folder that cannot be measured in time is probably the one
        sizes = {s.id: math.inf for s in up}

        def measure(scene: Scene) -> None:
            sizes[scene.id] = self._ask("size of a folder", lambda: self.launcher.disk_gb(scene.id), math.inf)

        in_parallel(measure, up, FOLDERS_WAIT_S)
        with self.lock:
            self._close(max(up, key=lambda s: sizes[s.id]), "low disk space")

    def _check_memory(self) -> None:
        free = self.free_pct = self._ask("free memory", self.probe.free_pct)
        self.disk_gb = self._ask("free disk space", self.probe.disk_gb)
        if free is None:
            free = 100  # unknown: only the size of a scene counts
        elif free < self.limits.evict_below_pct:
            self.recovering = True
        elif free >= self.limits.evict_until_pct:
            self.recovering = False
        with self.lock:
            live = [s.id for s in self.scenes.values() if s.status in LIVE]
            leaving = self._leaving()
        sizes = {sid: self._ask("size of a scene", lambda: self.launcher.size_gb(sid), 0) for sid in live}
        stop = []
        for sid, at_once in evictions(sizes, leaving, free, self.limits, self.recovering):
            too_big = sizes[sid] > self.limits.scene_max_gb
            reason = f"the scene took more than {self.limits.scene_max_gb} GB" if too_big else "low memory"
            with self.lock:
                scene = self.scenes.get(sid)
                if not scene or scene.status not in LIVE:
                    continue  # deleted meanwhile
                if at_once:
                    self._mark(scene, scene.reason or reason)
                    stop.append(scene)
                else:
                    self._close(scene, reason)
        in_parallel(self._stop, stop, STOP_WAIT_S)

    def _check_scenes(self) -> None:
        # The API of a scene is a process of its own: it goes on answering when Blender has crashed, and every
        # call would fail. Requests in flight have nothing to wait for either.
        with self.lock:
            live = [s for s in self.scenes.values() if s.status in LIVE]
        crashed = [s for s in live if not self._ask("state of Blender", lambda: self.launcher.alive(s.id), True)]
        with self.lock:
            crashed = [s for s in crashed if s.status in LIVE and self._mark(s, "Blender stopped")]
        in_parallel(self._stop, crashed, STOP_WAIT_S)
        with self.lock:
            # a scene that drags out its answer has one check running, not one more every round
            idle = [s for s in self.scenes.values() if s.status in LIVE and not s.checking]
            for scene in idle:
                scene.checking = True
        in_parallel(self._check_scene, idle, 2 * CHECK_TIMEOUT_S)
        with self.lock:
            dead = [s for s in self.scenes.values() if s.status in LIVE and s.silent >= SILENT_CHECKS
                    and not s.in_flight and self._mark(s, "Blender stopped")]
        in_parallel(self._stop, dead, STOP_WAIT_S)

    def _check_scene(self, scene: Scene) -> None:
        busy = scene.in_flight
        try:
            self._get(scene, "/health")
            scene.silent = 0
            scene.jobs = busy_jobs(self._get(scene, "/jobs"), self.limits)
        except (OSError, http.client.HTTPException) as e:
            log.debug("%s: %s", scene.id, type(e).__name__)
            if busy or scene.in_flight:
                scene.silent = 0
            elif getattr(e, "errno", None) not in LOCAL_SHORTAGE:
                scene.silent += 1
        except Exception as e:  # noqa: BLE001 - whatever the scene answered: the last count stays
            log.debug("%s: %s", scene.id, type(e).__name__)
        finally:
            scene.checking = False

    @staticmethod
    def _get(scene: Scene, path: str):
        conn = http.client.HTTPConnection(LOCAL, scene.ports[0], timeout=CHECK_TIMEOUT_S)
        try:
            conn.request("GET", path)
            res = conn.getresponse()
            if res.status != 200:
                raise http.client.HTTPException(res.status)
            return json.loads(res.read(MAX_JOBS_JSON))
        finally:
            conn.close()

    # -- helpers

    def _ask(self, what: str, question, default=None):
        """question(), or default when it fails. The same failure is logged once."""
        try:
            answer = question()
        except Exception as e:  # noqa: BLE001
            failure = f"{type(e).__name__}: {one_line(e)}"
            if self.failures.get(what) != failure:
                log.error("%s: %s", what, failure)
            self.failures[what] = failure
            return default
        self.failures.pop(what, None)
        return answer

    @staticmethod
    def _refused(owner: str, status: int, reason: str) -> Answer:
        log.info("refused a scene for %s: %s", owner, one_line(reason))
        return Answer(status, reason=reason)

    def _stop(self, scene: Scene) -> None:
        """Stops the processes. When that fails, tick() goes on trying."""
        for left in reversed(range(STOP_TRIES)):
            if self._try_stop(scene):
                return
            if left:
                time.sleep(STOP_RETRY_S)

    def _try_stop(self, scene: Scene) -> bool:
        """The place is free only when the processes are gone."""
        with scene.stop_lock:
            try:
                self.launcher.stop(scene.id)
            except Exception as e:  # noqa: BLE001
                failure = f"{type(e).__name__}: {one_line(e)}"
                if failure != scene.stop_failure:
                    log.error("%s did not stop, it keeps its place: %s", scene.id, failure)
                scene.stop_failure, scene.stuck_from = failure, -math.inf
                return False
            if scene.stop_failure:
                log.info("%s stopped at last", scene.id)
                scene.stop_failure = None
            with self.lock:
                self.scenes.pop(scene.id, None)
            return True

    # the rest needs the lock

    def _leaving(self) -> set[str]:
        """Scenes whose memory and folder come back soon."""
        now = self.clock()
        return {s.id for s in self.scenes.values()
                if s.status == "closing" or s.status == "stopping" and now < s.stuck_from}

    def _close(self, scene: Scene, reason: str) -> None:
        """The normal way to close an open scene: its Instance gets time to save it."""
        if scene.status == "up":
            scene.status, scene.reason = "closing", reason
            scene.close_at = self.clock() + self.limits.evict_grace_s
            log.info("closing %s of %s: %s", scene.id, scene.owner, reason)

    def _mark(self, scene: Scene, reason: str) -> bool:
        """The scene is closed for its Instance from now on. The caller stops it, once."""
        if scene.status == "stopping":
            return False
        scene.status, scene.stuck_from = "stopping", self.clock() + STOP_WAIT_S
        self.closed[scene.id] = Closed(scene.owner, reason, self.clock())
        log.info("closed %s of %s: %s", scene.id, scene.owner, reason)
        return True

    def _find(self, owner: str, scene_id: str) -> Scene:
        closed = self.closed.get(scene_id)
        if closed and closed.owner == owner:
            raise Answer(410, reason=closed.reason)
        scene = self.scenes.get(scene_id)
        if not scene or scene.owner != owner or scene.status not in LIVE:
            raise Answer(404, error="no such scene")
        return scene

    def _jobs(self) -> int:
        return sum(s.jobs for s in self.scenes.values())

    def _refusal(self) -> str | None:
        """Why a new scene may not open, or None."""
        if self.shutting_down:
            return "the host is shutting down"
        if not self.clean:
            return "leftovers of the last run are still there"
        if self.problem:
            return self.problem
        if self.warming:
            return self.warming
        if self.free_pct is None:
            return "free memory is unknown"
        if self.disk_gb is None:
            return "free disk space is unknown"
        return refuse_reason(len(self.scenes), self._jobs(), self.free_pct, self.disk_gb, self.limits)

    def _free_ports(self) -> tuple[int, int, int] | None:
        used = {port for s in self.scenes.values() for port in s.ports}
        free = []
        for port in range(self.ports_from, self.ports_from + 6 * self.limits.max_scenes):  # half of them to spare
            if port in used:
                continue
            with socket.socket() as s:
                # as the servers of a scene do: connections of the last scene linger on a port for 30 s
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind((LOCAL, port))
                except OSError:
                    continue
            free.append(port)
            if len(free) == 3:
                return tuple(free)
        return None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    host: Host

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.lock = threading.Lock()
        self.open: set[socket.socket] = set()
        self.strangers: dict[socket.socket, float] = {}  # no key yet -> when it is dropped, oldest first

    def verify_request(self, request, client_address):
        with self.lock:
            if len(self.open) >= MAX_CONNECTIONS:
                return False
            # the oldest goes, not the new one: a client with a key shows it at once
            if len(self.strangers) >= MAX_STRANGERS:
                self._drop_oldest()
            self.open.add(request)
            self.strangers[request] = time.monotonic() + KEY_WAIT_S
        return True

    def service_actions(self):  # serve_forever calls it every 0.1 s
        with self.lock:
            while self.strangers and next(iter(self.strangers.values())) <= time.monotonic():
                self._drop_oldest()

    def _drop_oldest(self):
        """Its thread wakes up, finds the connection ended and closes it."""
        request = next(iter(self.strangers))
        del self.strangers[request]
        try:
            request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # the client was faster

    def showed_key(self, request):
        with self.lock:
            self.strangers.pop(request, None)

    def shutdown_request(self, request):  # the end of every connection
        with self.lock:
            self.strangers.pop(request, None)
        super().shutdown_request(request)
        with self.lock:
            self.open.discard(request)

    def server_bind(self):
        # HTTPServer looks up the name of the address here, which can hang
        socketserver.TCPServer.server_bind(self)

    def handle_error(self, request, client_address):
        log.debug("connection failed: %s", type(sys.exception()).__name__)


class Handler(BaseHTTPRequestHandler):
    """One request per connection: an answer never leaves unread data for the next request."""

    protocol_version = "HTTP/1.1"
    timeout = CLIENT_TIMEOUT_S
    disable_nagle_algorithm = True
    server: Server

    def log_message(self, *args):
        pass

    def handle_any(self):
        self.close_connection = True
        self.unread = 0  # bytes of the request body
        self.answered = False
        self.drain_s = STRANGER_DRAIN_S
        try:
            try:
                self._route()
            except Answer as a:
                self._json(a.status, a.body)
            except OSError:
                raise
            except Exception as e:  # noqa: BLE001
                log.error("%s request failed: %s", self.command, type(e).__name__)
                if not self.answered:
                    self._json(500, {"error": "the host failed"})
            # closing with unread data would reset the connection before the client reads the answer
            end = time.monotonic() + self.drain_s
            while self.unread and (left := end - time.monotonic()) > 0:
                self.connection.settimeout(left)
                self._read()
        except OSError:
            pass  # the client hung up

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def _route(self) -> None:
        host = self.server.host
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or not all(re.fullmatch(r"[0-9]{1,15}", n) for n in lengths):
            raise Answer(400, error="bad Content-Length")
        self.unread = int(lengths[0]) if lengths else 0
        owner = host.owner_of(self.headers.get("Authorization"))
        if not owner:
            raise Answer(401, error="unknown key")
        self.server.showed_key(self.connection)
        self.drain_s = DRAIN_S
        if self.headers.get("Transfer-Encoding"):
            raise Answer(411, error="send the body with a Content-Length")
        if not re.fullmatch(r"[!-~]+", self.path):
            raise Answer(400, error="bad path")

        path, mark, query = self.path.partition("?")
        if (self.command, path) == ("GET", "/health"):
            return self._json(200, host.health())
        if (self.command, path) == ("POST", "/scenes"):
            return self._open(owner)
        match = SCENE_PATH.fullmatch(path)
        if not match:
            raise Answer(404, error="not found")
        scene_id, rest = match[1], match[2] or ""
        if rest == "/mcp":
            return self._proxy(owner, scene_id, 1, rest + mark + query)
        if api := API_PATH.fullmatch(rest):
            return self._proxy(owner, scene_id, 0, api[1] + mark + query)
        if (self.command, rest) == ("GET", ""):
            return self._json(200, host.view(owner, scene_id))
        if (self.command, rest) == ("DELETE", ""):
            host.delete(owner, scene_id)
            return self._json(200, {"ok": True})
        if (self.command, rest) == ("POST", "/timeout"):
            host.view(owner, scene_id)  # 404 and 410 come before a complaint about the body
            return self._json(200, host.extend(owner, scene_id, self._body()))
        raise Answer(404, error="not found")

    def _open(self, owner: str) -> None:
        opened = self.server.host.open(owner, self._body())
        try:
            if self._hung_up():
                raise ClientGone
            self._json(200, opened)
        except OSError:  # nobody knows the id of this scene
            self.server.host.delete(owner, opened["id"], "the client hung up")
            raise

    def _hung_up(self) -> bool:
        self.connection.setblocking(False)
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        finally:
            self.connection.settimeout(self.timeout)

    def _read(self) -> bytes:
        """The next piece of the request body."""
        try:
            data = self.rfile.read1(min(self.unread, BUFFER))  # what is there, without waiting for more
        except OSError as e:
            raise ClientGone from e
        if not data:
            raise ClientGone
        self.unread -= len(data)
        return data

    def _body(self) -> dict:
        if self.unread > MAX_JSON:
            raise Answer(413, error="the body is too long")
        data = b""
        while self.unread:
            data += self._read()
        try:
            body = json.loads(data)
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise Answer(400, error="the body must be a JSON object")
        return body

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.answered = True
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _proxy(self, owner: str, scene_id: str, door: int, target: str) -> None:
        host = self.server.host
        with host.using(owner, scene_id) as scene:
            conn = http.client.HTTPConnection(LOCAL, scene.ports[door], timeout=host.proxy_timeout_s)
            try:
                try:
                    res = self._pass_request(conn, target)
                except ClientGone:
                    raise
                except (OSError, http.client.HTTPException) as e:
                    host.view(owner, scene_id)  # answers 410 when the scene was closed meanwhile
                    if isinstance(e, TimeoutError):
                        raise Answer(504, error=f"the scene did not answer in {host.proxy_timeout_s} s") from e
                    raise Answer(502, error="Blender does not answer") from e
                self._pass_answer(res)
            finally:
                conn.close()

    def _pass_request(self, conn: http.client.HTTPConnection, target: str) -> http.client.HTTPResponse:
        named = {name.strip().lower() for name in self.headers.get("Connection", "").split(",")}
        ours = HOP_BY_HOP | (named - {"content-length"}) | {"authorization", "host", "expect"}
        conn.putrequest(self.command, target, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"{LOCAL}:{conn.port}")
        conn.putheader("Connection", "close")
        for name, value in self.headers.items():
            if name.lower() not in ours:
                try:
                    conn.putheader(name, value)
                except ValueError as e:
                    raise Answer(400, error="bad header") from e
        conn.endheaders()
        while self.unread:
            data = self._read()
            try:
                conn.send(data)
            except (BrokenPipeError, ConnectionResetError):
                break  # the scene does not want the rest, its answer may be waiting
        return conn.getresponse()

    def _pass_answer(self, res: http.client.HTTPResponse) -> None:
        self.answered = True
        self.send_response_only(res.status, res.reason)
        for name, value in res.getheaders():
            if name.lower() not in HOP_BY_HOP | {"content-length"}:
                self.send_header(name, value)
        chunked = False
        if res.length is None:  # a stream; HTTP/1.0 clients read it until the end of the connection
            chunked = self.request_version != "HTTP/1.0"
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
        elif res.status not in (204, 304):
            self.send_header("Content-Length", str(res.length))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while data := res.read1(BUFFER):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
        except http.client.HTTPException:
            return  # cut short, and the client sees that: no last chunk
        if chunked:
            self.wfile.write(b"0\r\n\r\n")


def log_handler(file: str | None) -> logging.Handler:
    if not file:
        return logging.StreamHandler(sys.stdout)
    return logging.handlers.RotatingFileHandler(file, maxBytes=LOG_BYTES, backupCount=LOG_FILES - 1)


def main() -> None:
    config = json.loads(Path(sys.argv[1]).read_text())
    logging.basicConfig(level=logging.INFO, handlers=[log_handler(config.get("log_file"))], format="%(asctime)s %(message)s")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)  # launchd gives 256
    if soft < min(MAX_FILES, hard):
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(MAX_FILES, hard), hard))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # in a thread: the main one may hold the lock of the event at this moment
        signal.signal(sig, lambda *_: threading.Thread(target=stop.set).start())
    from scene import MacProbe, SeatbeltLauncher

    config["config_file"] = str(Path(sys.argv[1]).resolve())  # the probe tries to read it from a scene
    launcher = SeatbeltLauncher(config)
    host = Host(config, launcher, MacProbe(config))
    host.start(launcher.warm_up)
    host.run(stop)
    launcher.close()


if __name__ == "__main__":
    main()
