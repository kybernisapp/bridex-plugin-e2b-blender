"""The host service over real HTTP, with a fake Blender and a fake clock.

  python3 -m unittest host.tests.test_bxhost -v
"""
import errno
import hashlib
import http.client
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from host import bxhost
from host.bxhost import Host
from host.tests.fake_scene import FakeLauncher, FakeProbe

KEYS = {"team-a": "key-of-team-a", "team-b": "key-of-team-b"}
VERSIONS = {"protocol": 1, "blender": "5.3.1", "mcp": "2.7.0"}
DAY = 24 * 3600


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class HostTest(unittest.TestCase):
    settings = {}

    def setUp(self):
        self.launcher, self.probe = FakeLauncher(), FakeProbe()
        self.now = 1_000_000.0
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "versions.json").write_text(json.dumps(VERSIONS))
        self.log = Lines()
        logger = logging.getLogger("bxhost")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(self.log)
        self.addCleanup(logger.removeHandler, self.log)
        self.constant(STOP_RETRY_S=0)
        self.config = {
            "listen": "127.0.0.1", "port": 0, "app_dir": str(self.tmp), "ports_from": 28800,
            "tokens": {name: hashlib.sha256(key.encode()).hexdigest() for name, key in KEYS.items()},
            **self.settings}
        self.host = Host(self.config, self.launcher, self.probe, clock=lambda: self.now)
        self.prepare()
        self.host.start()
        self.addCleanup(self.host.shutdown)
        self.addCleanup(self.launcher.gate.set)

    def prepare(self):
        pass

    def constant(self, **values):
        patch = mock.patch.multiple(bxhost, **values)
        patch.start()
        self.addCleanup(patch.stop)

    def connect(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.host.port, timeout=20)
        self.addCleanup(conn.close)
        return conn

    def ask(self, method, path, body=None, who="team-a", headers=None):
        """(status, parsed JSON)"""
        conn = self.connect()
        headers = {"Authorization": f"Bearer {KEYS.get(who, who)}"} if headers is None else headers
        if isinstance(body, dict):
            body = json.dumps(body)
        conn.request(method, path, body, headers)
        res = conn.getresponse()
        return res.status, json.loads(res.read())

    def raw(self, data):
        with socket.create_connection(("127.0.0.1", self.host.port), timeout=10) as s:
            s.sendall(data)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        return out

    def open(self, who="team-a", timeout=600, **extra):
        return self.ask("POST", "/scenes", {"timeout": timeout, "metadata": {}, **VERSIONS, **extra}, who)

    def scene(self, who="team-a", **kw):
        status, body = self.open(who, **kw)
        self.assertEqual(status, 200, body)
        return body["id"]

    def health(self):
        return self.ask("GET", "/health")[1]

    def stops(self, sid):
        return self.launcher.calls.count(("stop", sid))


class Keys(HostTest):
    def test_no_key_and_a_wrong_key(self):
        sid = self.scene()
        for method, path in [("GET", "/health"), ("POST", "/scenes"), ("GET", f"/scenes/{sid}"),
                             ("DELETE", f"/scenes/{sid}"), ("GET", f"/scenes/{sid}/api/health"), ("GET", "/other")]:
            for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer "},
                            {"Authorization": f"Basic {KEYS['team-a']}"}, {"Authorization": "Bearer \xff\xfe"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.ask(method, path, headers=headers)[0], 401)
        self.assertEqual(self.ask("GET", f"/scenes/{sid}")[1]["status"], "up")

    def test_a_scene_of_another_instance_is_unknown(self):
        sid = self.scene("team-a")
        paths = [("GET", ""), ("DELETE", ""), ("POST", "/timeout"), ("GET", "/api/health"), ("POST", "/api/exec"),
                 ("PUT", "/api/files?path=/work/x"), ("POST", "/mcp"), ("GET", "/mcp"), ("DELETE", "/mcp")]
        for method, rest in paths:
            with self.subTest(method=method, rest=rest):
                other = self.ask(method, f"/scenes/{sid}{rest}", {"timeout": 5}, "team-b")
                unknown = self.ask(method, f"/scenes/mac-000000000000{rest}", {"timeout": 5}, "team-b")
                self.assertEqual(other[0], 404)
                self.assertEqual(other, unknown)
        self.assertEqual(self.launcher.scenes[sid].requests, [])
        self.assertEqual(self.ask("DELETE", f"/scenes/{sid}")[0], 200)
        self.assertEqual(self.ask("GET", f"/scenes/{sid}", who="team-b")[0], 404)  # closed: still not theirs
        self.assertEqual(self.ask("DELETE", f"/scenes/{sid}", who="team-b")[0], 404)

    def test_keys_stay_out_of_the_log_and_health(self):
        self.scene()
        self.open(blender="5.2.2")
        self.ask("GET", "/health", who="a-wrong-key")
        text = "\n".join(self.log.lines) + json.dumps(self.health())
        self.assertIn("team-a", text)
        for secret in [*KEYS.values(), *self.config["tokens"].values(), "a-wrong-key"]:
            self.assertNotIn(secret, text)

    def test_a_token_that_is_not_a_sha256_is_refused_at_start(self):
        with self.assertRaisesRegex(ValueError, "team-a"):
            Host({**self.config, "tokens": {"team-a": "plain-key"}}, self.launcher, self.probe)


class Opening(HostTest):
    def test_open_and_look(self):
        self.launcher.renders = 2
        status, body = self.open(timeout=600)
        self.assertEqual((status, body["expires_at"]), (200, self.now + 600))
        self.assertRegex(body["id"], r"^mac-[0-9a-f]{12}$")
        self.assertEqual(self.ask("GET", f"/scenes/{body['id']}"), (200, {
            "id": body["id"], "status": "up", "reason": None, "expires_at": self.now + 600}))
        self.host.tick()
        self.assertEqual(self.health(), {"ok": True, **VERSIONS, "scenes": 1, "max_scenes": 6, "jobs": 0, "cpu_renders": 2,
                                         "accepting": True, "reason": None})

    def test_the_seventh_scene(self):
        for i in range(6):
            self.scene("team-a" if i % 2 else "team-b")
        t0 = time.monotonic()
        self.assertEqual(self.open(), (503, {"reason": "all 6 scenes are open"}))
        self.assertLess(time.monotonic() - t0, 1)
        health = self.health()
        self.assertEqual((health["scenes"], health["accepting"], health["reason"]), (6, False, "all 6 scenes are open"))

    def test_other_versions(self):
        for other in ({"blender": "5.2.2"}, {"mcp": "2.6.0"}, {"protocol": 2}, {"blender": None}):
            with self.subTest(other):
                status, body = self.open(**other)
                self.assertEqual(status, 409)
                self.assertIn(next(iter(other)), body["reason"])
        self.assertEqual(self.launcher.scenes, {})

    def test_two_at_once_for_the_last_place(self):
        for _ in range(5):
            self.scene()
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda _: self.open()[0], range(2)))
        self.assertEqual(sorted(answers), [200, 503])
        self.assertEqual(len(self.launcher.scenes), 6)

    def test_a_slow_start_blocks_nobody_and_holds_its_place(self):
        first = self.scene()
        self.launcher.gate.clear()
        self.launcher.starting.clear()
        with ThreadPoolExecutor(1) as pool:
            opening = pool.submit(self.open)
            self.assertTrue(self.launcher.starting.wait(5))
            t0 = time.monotonic()
            self.assertEqual(self.health()["scenes"], 2)
            self.assertEqual(self.ask("GET", f"/scenes/{first}/api/health")[0], 200)
            self.host.tick()
            self.assertLess(time.monotonic() - t0, 1)
            self.now += 20  # the lifetime counts from the moment the scene is ready
            self.launcher.gate.set()
            self.assertEqual(opening.result()[1]["expires_at"], self.now + 600)

    def test_a_failed_start_gives_the_place_back(self):
        self.launcher.start_error = RuntimeError("no Metal")
        for _ in range(7):
            self.assertEqual(self.open(), (503, {"reason": "Blender did not start"}))
        self.assertEqual(self.health()["scenes"], 0)
        started = [sid for call, sid in self.launcher.calls if call == "start"]
        self.assertTrue(all(self.stops(sid) for sid in started))
        self.launcher.start_error = None
        self.scene()

    def test_a_client_that_hung_up_leaves_no_scene(self):
        self.launcher.gate.clear()
        body = json.dumps({"timeout": 600, **VERSIONS}).encode()
        s = socket.create_connection(("127.0.0.1", self.host.port))
        s.sendall(b"POST /scenes HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer key-of-team-a\r\n"
                  b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
        self.assertTrue(self.launcher.starting.wait(5))
        s.close()
        self.launcher.gate.set()
        self.until(lambda: self.health()["scenes"] == 0)
        self.assertEqual(self.launcher.scenes, {})

    def until(self, ready):
        end = time.monotonic() + 5
        while not ready():
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(0.01)

    def test_a_taken_port_is_skipped(self):
        with socket.create_server(("127.0.0.1", 28801)):
            self.assertEqual(self.ask("GET", f"/scenes/{self.scene()}/api/health")[0], 200)

    def test_a_port_with_lingering_connections_is_used_again(self):
        ports = []
        for _ in range(2):
            sid = self.scene()
            ports.append(self.host.scenes[sid].ports)
            for _ in range(3):
                self.host.tick()  # every check leaves a closed connection behind
                self.ask("GET", f"/scenes/{sid}/api/health")
            self.ask("DELETE", f"/scenes/{sid}")
        self.assertEqual(ports[0], ports[1])

    def test_jobs_and_long_calls_fill_the_host(self):
        sid = self.scene()
        self.launcher.scenes[sid].jobs = [
            {"kind": "background", "status": "running", "elapsed_s": 1},
            {"kind": "background", "status": "running", "elapsed_s": 1},
            {"kind": "live", "status": "running", "elapsed_s": 31}]
        self.host.tick()
        self.assertEqual(self.health()["jobs"], 3)
        self.assertEqual(self.open(), (503, {"reason": "3 jobs are running"}))

    def test_a_jobs_list_that_makes_no_sense(self):
        sid = self.scene()
        self.launcher.scenes[sid].jobs = [{"status": "running", "kind": "live", "elapsed_s": "long"}, 5]
        self.host.tick()
        self.assertEqual(self.health()["jobs"], 0)

    def test_low_memory_and_unknown_memory(self):
        self.probe.free = 19.0
        self.host.tick()
        self.assertEqual(self.open(), (503, {"reason": "low memory"}))
        self.probe.free = OSError("no such tool")
        self.host.tick()
        self.assertEqual(self.open(), (503, {"reason": "free memory is unknown"}))
        self.probe.free = 80.0
        self.host.tick()
        self.scene()

    def test_a_hole_in_the_isolation(self):
        self.probe.problem = "a scene reached 192.0.2.1:80"
        self.host.check_isolation()
        self.assertEqual(self.open(), (503, {"reason": "a scene reached 192.0.2.1:80"}))
        health = self.health()
        self.assertEqual((health["accepting"], health["reason"]), (False, "a scene reached 192.0.2.1:80"))
        self.probe.problem = OSError("sandbox-exec")
        self.host.check_isolation()
        self.assertEqual(self.open(), (503, {"reason": "isolation is not proved: sandbox-exec"}))
        self.probe.problem = None
        self.host.check_isolation()
        self.scene()

    def test_a_hole_is_looked_at_again_soon(self):
        problems = ["a hole", "a hole", None]
        waits = []

        class Stop:
            def wait(_, seconds):
                waits.append(seconds)
                if not problems:
                    return True
                self.probe.problem = problems.pop(0)
        self.host.watch_isolation(Stop())
        self.assertEqual(waits, [3600, 60, 60, 3600])

    def test_bad_bodies(self):
        for body in ("", "{", "[]", "[" * 60000, json.dumps(VERSIONS)):
            self.assertEqual(self.ask("POST", "/scenes", body)[0], 400)
        for timeout in (0, -1, "60", True, None, 1e9, float("nan"), float("inf")):
            with self.subTest(timeout=timeout):
                self.assertEqual(self.open(timeout=timeout)[0], 400)
        self.assertEqual(self.ask("POST", "/scenes", " " * 70000)[0], 413)
        self.assertEqual(self.launcher.scenes, {})


class Lifetime(HostTest):
    def test_time_is_up(self):
        sid = self.scene(timeout=60)
        self.now += 59
        self.ask("GET", f"/scenes/{sid}/api/health")  # work does not extend the life
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 200)
        self.now += 1
        self.host.tick()
        self.assertEqual((self.stops(sid), self.health()["scenes"]), (1, 0))
        for method, rest in [("GET", ""), ("POST", "/timeout"), ("GET", "/api/health"), ("POST", "/mcp")]:
            self.assertEqual(self.ask(method, f"/scenes/{sid}{rest}", {"timeout": 60}), (410, {"reason": "idle"}))
        self.assertEqual(self.ask("DELETE", f"/scenes/{sid}"), (200, {"ok": True}))
        self.now += DAY + 1
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 404)

    def test_extending(self):
        sid = self.scene(timeout=60)
        self.now += 50
        status, body = self.ask("POST", f"/scenes/{sid}/timeout", {"timeout": 60})
        self.assertEqual((status, body), (200, {"id": sid, "status": "up", "reason": None, "expires_at": self.now + 60}))
        self.now += 50
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 200)
        self.assertEqual(self.ask("POST", f"/scenes/{sid}/timeout", {"timeout": -5})[0], 400)

    def test_delete_twice(self):
        sid = self.scene()
        for _ in range(2):
            self.assertEqual(self.ask("DELETE", f"/scenes/{sid}"), (200, {"ok": True}))
        self.assertEqual((self.stops(sid), self.health()["scenes"]), (1, 0))
        self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (410, {"reason": "deleted"}))

    def test_a_scene_that_does_not_stop_keeps_its_place(self):
        sid = self.scene()
        self.launcher.stop_error = RuntimeError("busy")
        self.assertEqual(self.ask("DELETE", f"/scenes/{sid}")[0], 200)
        self.assertEqual((self.stops(sid), self.health()["scenes"]), (3, 1))
        self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (410, {"reason": "deleted"}))
        for n in (4, 5):
            self.host.tick()
            self.assertEqual((self.stops(sid), self.health()["scenes"]), (n, 1))
        self.assertEqual(sum("did not stop" in line for line in self.log.lines), 1)
        self.launcher.stop_error = None
        self.host.tick()
        self.assertEqual((self.launcher.scenes, self.health()["scenes"]), ({}, 0))
        self.host.tick()
        self.assertEqual(self.stops(sid), 6)

    def test_a_failed_start_that_does_not_stop_keeps_its_place(self):
        self.launcher.start_error = self.launcher.stop_error = RuntimeError("busy")
        self.assertEqual(self.open()[0], 503)
        self.assertEqual(self.health()["scenes"], 1)
        self.launcher.stop_error = None
        self.host.tick()
        self.assertEqual(self.health()["scenes"], 0)

    def test_blender_stopped(self):
        sid = self.scene()
        self.launcher.scenes[sid].die()
        for _ in range(2):
            self.host.tick()
        status, body = self.ask("GET", f"/scenes/{sid}/api/health")
        self.assertEqual((status, list(body)), (502, ["error"]))
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (410, {"reason": "Blender stopped"}))
        self.assertEqual(self.health()["scenes"], 0)

    def test_blender_stopped_and_its_servers_did_not(self):
        """bridex_api.py is a process of its own: it answers, and every call fails."""
        crashed, saving, fine = self.scene(), self.scene(), self.scene()
        self.launcher.sizes[saving] = 17.0
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{saving}")[1]["status"], "closing")
        with ThreadPoolExecutor(1) as pool:
            slow = pool.submit(self.ask, "GET", f"/scenes/{crashed}/api/slow?s=5")  # keeps no dead scene open
            while not [r for r in self.launcher.scenes[crashed].requests if "slow" in r[1]]:
                time.sleep(0.01)
            self.launcher.crashed |= {crashed, saving}
            self.host.tick()
            self.assertEqual(slow.result(), (410, {"reason": "Blender stopped"}))
        for sid in (crashed, saving):
            self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (410, {"reason": "Blender stopped"}))
            self.assertEqual(self.stops(sid), 1)
        self.assertEqual(self.ask("GET", f"/scenes/{fine}")[1]["status"], "up")

    def test_blender_stopped_while_the_scene_opened_or_closed(self):
        self.launcher.gate.clear()
        self.launcher.starting.clear()
        with ThreadPoolExecutor(1) as pool:
            opening = pool.submit(self.scene)
            self.assertTrue(self.launcher.starting.wait(5))
            self.host.tick()  # not asked about: only start() knows whether it is ready
            self.launcher.gate.set()
            sid = opening.result()
        self.launcher.crashed.add(sid)
        self.launcher.stop_error = RuntimeError("busy")
        self.assertEqual(self.ask("DELETE", f"/scenes/{sid}")[0], 200)
        self.launcher.stop_error = None
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (410, {"reason": "deleted"}))
        self.assertEqual([l for l in self.log.lines if "Error" in l and "did not stop" not in l], [])

    def test_a_launcher_that_cannot_tell_closes_nothing(self):
        sid = self.scene()
        with mock.patch.object(self.launcher, "alive", side_effect=OSError("no answer")):
            for _ in range(4):
                self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}")[1]["status"], "up")

    def test_a_silent_scene_with_a_request_in_flight_stays(self):
        sid = self.scene()
        with ThreadPoolExecutor(1) as pool:
            slow = pool.submit(self.ask, "GET", f"/scenes/{sid}/api/slow?s=0.5")
            while not self.launcher.scenes[sid].requests:
                time.sleep(0.01)
            self.launcher.scenes[sid].die()  # no new connections, the open one goes on
            for _ in range(4):
                self.host.tick()
            self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 200)
            self.assertEqual(slow.result(), (200, {"slept": True}))
        for status in (200, 200, 410):  # the count starts when the request is over
            self.host.tick()
            self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], status)

    def test_a_shortage_on_the_host_is_not_silence(self):
        sid = self.scene()
        for code in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS):
            with mock.patch.object(http.client.HTTPConnection, "connect", side_effect=OSError(code, "")):
                for _ in range(4):
                    self.host.tick()
            self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 200)


class Memory(HostTest):
    def setUp(self):
        super().setUp()
        self.small, self.big = self.scene(), self.scene()
        self.launcher.sizes = {self.small: 2.0, self.big: 5.0}

    def status(self, sid):
        code, body = self.ask("GET", f"/scenes/{sid}")
        return body["status"] if code == 200 else (code, body["reason"])

    def test_the_biggest_scene_gets_time_to_save(self):
        self.probe.free = 9.0
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{self.big}"), (200, {
            "id": self.big, "status": "closing", "reason": "low memory", "expires_at": self.now + 120}))
        self.assertEqual(self.status(self.small), "up")
        self.assertEqual(self.ask("GET", f"/scenes/{self.big}/api/health")[0], 200)  # the plugin saves now
        self.ask("POST", f"/scenes/{self.big}/timeout", {"timeout": 900})  # wins no time
        self.now += 119
        self.host.tick()
        self.assertEqual(self.status(self.big), "closing")
        self.probe.free = 25.0
        self.now += 1
        self.host.tick()
        self.assertEqual(self.status(self.big), (410, "low memory"))
        self.assertEqual(self.status(self.small), "up")

    def test_goes_on_until_there_is_room_again(self):
        self.probe.free = 9.0
        self.host.tick()
        self.now += 120
        self.probe.free = 15.0
        self.host.tick()
        self.assertEqual((self.status(self.big), self.status(self.small)), ((410, "low memory"), "closing"))

    def test_fifteen_percent_alone_closes_nothing(self):
        self.probe.free = 15.0
        self.host.tick()
        self.assertEqual((self.status(self.big), self.status(self.small)), ("up", "up"))

    def test_a_scene_that_is_too_big(self):
        self.launcher.sizes[self.big] = 17.0
        self.probe.free = 15.0
        self.host.tick()
        self.assertEqual(self.status(self.big), "closing")
        self.assertEqual(self.ask("GET", f"/scenes/{self.big}")[1]["reason"], "the scene took more than 16 GB")
        self.now += 120
        self.host.tick()
        self.assertEqual(self.status(self.small), "up")  # an eviction for size does not go on to 20%

    def test_delete_while_closing(self):
        self.probe.free = 9.0
        self.host.tick()
        self.assertEqual(self.ask("DELETE", f"/scenes/{self.big}")[0], 200)
        self.assertEqual((self.stops(self.big), self.health()["scenes"]), (1, 1))

    def test_a_scene_that_does_not_stop_blocks_no_eviction(self):
        self.launcher.stop_error = RuntimeError("busy")
        self.ask("DELETE", f"/scenes/{self.big}")
        self.probe.free = 9.0
        self.host.tick()
        self.assertEqual(self.status(self.small), "closing")
        self.launcher.stop_error = None

    def test_the_largest_folder_goes_when_the_disk_is_low(self):
        self.launcher.folders = {self.small: 30.0, self.big: 3.0}
        self.probe.disk = 25.0
        self.host.tick()
        self.assertNotIn("disk_gb", [name for name, _ in self.launcher.calls])  # measuring takes time
        self.probe.disk = 24.0
        self.host.tick()
        self.assertEqual(self.ask("GET", f"/scenes/{self.small}"), (200, {
            "id": self.small, "status": "closing", "reason": "low disk space", "expires_at": self.now + 120}))
        self.host.tick()
        self.assertEqual(self.status(self.big), "up")  # one at a time
        self.now += 120
        self.host.tick()
        self.assertEqual(self.status(self.small), (410, "low disk space"))
        self.assertEqual(self.status(self.big), "closing")  # the disk is still low

    def test_a_folder_that_cannot_be_measured_counts_as_the_largest(self):
        self.launcher.folders = {self.small: TimeoutError("du"), self.big: 90.0}
        self.probe.disk = 10.0
        self.host.tick()
        self.assertEqual((self.status(self.small), self.status(self.big)), ("closing", "up"))

    def test_a_hole_closes_the_open_scenes(self):
        self.probe.problem = "a scene reaches 192.0.2.1 port 80"
        self.host.check_isolation()
        for sid in (self.small, self.big):
            self.assertEqual(self.ask("GET", f"/scenes/{sid}"), (200, {
                "id": sid, "status": "closing", "reason": "isolation failed", "expires_at": self.now + 120}))
        self.assertEqual(self.open(), (503, {"reason": "a scene reaches 192.0.2.1 port 80"}))
        self.now += 120
        self.host.tick()
        self.assertEqual(self.status(self.small), (410, "isolation failed"))

    def test_a_scene_that_was_starting_when_the_hole_was_found_closes_too(self):
        self.launcher.gate.clear()
        self.launcher.starting.clear()
        with ThreadPoolExecutor(1) as pool:
            opening = pool.submit(self.scene)
            self.assertTrue(self.launcher.starting.wait(5))
            self.probe.problem = "a hole"
            self.host.check_isolation()
            self.launcher.gate.set()
            late = opening.result()
        self.host.tick()
        self.assertEqual(self.status(late), "closing")

    def test_an_unproved_isolation_closes_nothing(self):
        self.probe.problem = OSError("192.0.2.1 port 80: timeout")
        self.host.check_isolation()
        self.host.tick()
        self.assertEqual((self.status(self.small), self.status(self.big)), ("up", "up"))
        self.assertEqual(self.open(), (503, {"reason": "isolation is not proved: 192.0.2.1 port 80: timeout"}))

    def test_no_time_left(self):
        self.probe.free = 4.0
        self.host.tick()
        self.assertEqual(self.status(self.big), (410, "low memory"))
        self.assertEqual((self.stops(self.big), self.status(self.small)), (1, "up"))


class Passing(HostTest):
    settings = {"proxy_timeout_s": 1}

    def test_a_big_file_with_a_hard_name(self):
        sid = self.scene()
        source = self.tmp / "source"
        digest = hashlib.sha256()
        with open(source, "wb") as f:
            for _ in range(80):
                block = os.urandom(1 << 20)
                digest.update(block)
                f.write(block)
        name = "/work/in/Мой файл 1.bin"
        url = f"/scenes/{sid}/api/files?path={quote(name)}"
        headers = {"Authorization": "Bearer key-of-team-a", "Content-Length": str(80 << 20)}
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with open(source, "rb") as f:
            conn = self.connect()
            conn.request("PUT", url, f, headers)
            self.assertEqual(json.loads(conn.getresponse().read()), {"ok": True})
        self.assertEqual(list(self.launcher.scenes[sid].files), [name])
        conn = self.connect()
        conn.request("GET", url, headers={"Authorization": "Bearer key-of-team-a"})
        res = conn.getresponse()
        self.assertEqual((res.status, res.headers["Content-Length"]), (200, str(80 << 20)))
        back = hashlib.sha256()
        while data := res.read(65536):
            back.update(data)
        self.assertEqual(back.digest(), digest.digest())
        self.assertLess(tracemalloc.get_traced_memory()[1], 8 << 20)  # streamed, not kept

    def test_answers_pass_unchanged_and_the_key_does_not(self):
        sid = self.scene()
        conn = self.connect()
        conn.request("POST", f"/scenes/{sid}/api/echo?a=1&b=%2F..", b"\x00\xffbody",
                     {"Authorization": "Bearer key-of-team-a", "X-Mine": "yes", "Connection": "X-Hop", "X-Hop": "1"})
        res = conn.getresponse()
        self.assertEqual((res.status, res.headers["X-Scene"], res.headers.get_all("Content-Type"), res.read()),
                         (201, "kept", ["text/plain"], b"\x00\xffbody"))
        method, target, headers = self.launcher.scenes[sid].requests[-1]
        self.assertEqual((method, target, headers["X-Mine"]), ("POST", "/echo?a=1&b=%2F..", "yes"))
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("X-Hop", headers)
        self.assertEqual(self.ask("GET", f"/scenes/{sid}/api/nothing"), (404, {"error": "not found"}))

    def test_an_answer_before_the_end_of_the_body(self):
        sid = self.scene()
        for size in [1 << 20, 8 << 20] * 5:
            self.assertEqual(self.ask("PUT", f"/scenes/{sid}/api/refuse", b"x" * size),
                             (400, {"error": "absolute path required"}))

    def test_the_length_of_a_body_always_passes(self):
        headers = {"Authorization": "Bearer key-of-team-a", "Connection": "close, Content-Length"}
        conn = self.connect()
        conn.request("POST", f"/scenes/{self.scene()}/api/echo", b"body", headers)
        self.assertEqual(conn.getresponse().read(), b"body")

    def test_mcp_events_arrive_at_once(self):
        sid = self.scene()
        conn = self.connect()
        conn.request("POST", f"/scenes/{sid}/mcp", b"{}", {"Authorization": "Bearer key-of-team-a"})
        res = conn.getresponse()
        self.assertEqual(res.headers["mcp-session-id"], "s1")
        self.assertEqual(res.read1(100), b"data: first\n\n")  # the second one is not sent yet
        self.launcher.scenes[sid].more.set()
        self.assertEqual(res.read(), b"data: second\n\n")

    def test_slow_answers(self):
        sid = self.scene()
        self.assertEqual(self.ask("GET", f"/scenes/{sid}/api/slow?s=0.8"), (200, {"slept": True}))
        self.assertEqual(self.ask("GET", f"/scenes/{sid}/api/slow?s=1.5")[0], 504)
        self.assertEqual(Host({**self.config, "proxy_timeout_s": 180}, self.launcher, self.probe).proxy_timeout_s, 180)
        del self.config["proxy_timeout_s"]
        self.assertEqual(Host(self.config, self.launcher, self.probe).proxy_timeout_s, 180)

    def test_an_answer_cut_short_looks_cut_short(self):
        conn = self.connect()
        conn.request("GET", f"/scenes/{self.scene()}/api/cut", headers={"Authorization": "Bearer key-of-team-a"})
        with self.assertRaises(http.client.IncompleteRead):
            conn.getresponse().read()

    def test_a_scene_deleted_under_a_request(self):
        sid = self.scene()
        with ThreadPoolExecutor(1) as pool:
            slow = pool.submit(self.ask, "GET", f"/scenes/{sid}/api/slow?s=0.9")
            while not self.launcher.scenes[sid].requests:
                time.sleep(0.01)
            self.assertEqual(self.ask("DELETE", f"/scenes/{sid}")[0], 200)
            self.assertEqual(slow.result(), (410, {"reason": "deleted"}))

    def test_only_two_doors_into_a_scene(self):
        sid = self.scene()
        for path in (f"/scenes/{sid}/api", f"/scenes/{sid}/api/", f"/scenes/{sid}/api/../mcp", f"/scenes/{sid}/api/./jobs",
                     f"/scenes/{sid}/api/%2e%2e/jobs", f"/scenes/{sid}/api//jobs", f"/scenes/{sid}/mcp/x",
                     f"/scenes/{sid}/mcp/../api/jobs", f"/scenes/{sid}/other", f"/scenes/../scenes/{sid}",
                     f"http://127.0.0.1:1/scenes/{sid}/api/jobs", f"/scenes/{sid}/api\\jobs", "*", "/", "/scenes"):
            with self.subTest(path):
                answer = self.raw(f"GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer key-of-team-a\r\n\r\n".encode())
                self.assertRegex(answer, rb"^HTTP/1.1 40[045] ")
        self.assertEqual(self.launcher.scenes[sid].requests, [])

    def test_malformed_requests(self):
        sid = self.scene()
        auth = b"Host: x\r\nAuthorization: Bearer key-of-team-a\r\n"
        put = b"PUT /scenes/%s/api/files?path=/work/x HTTP/1.1\r\n" % sid.encode()
        cases = {
            b"\x00\x01\x02\r\n\r\n": b"400",
            b"GET /scenes/%s/api/jobs?\xff HTTP/1.1\r\n" % sid.encode() + auth + b"\r\n": b"400",
            put + auth + b"Content-Length: -5\r\n\r\n": b"400",
            put + auth + b"Content-Length: 1x\r\n\r\n": b"400",
            put + auth + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nab": b"400",
            put + auth + b"Transfer-Encoding: chunked\r\n\r\n1\r\na\r\n0\r\n\r\n": b"411",
            b"BREW /health HTTP/1.1\r\n" + auth + b"\r\n": b"501",
        }
        for request, code in cases.items():
            with self.subTest(request):
                self.assertIn(b" %s " % code, self.raw(request).split(b"\r\n")[0])
        self.assertEqual(self.launcher.scenes[sid].requests, [])
        self.assertEqual(self.health()["scenes"], 1)

    def test_a_refusal_reaches_a_client_that_is_still_sending(self):
        self.assertEqual(self.ask("PUT", "/scenes/mac-000000000000/api/files?path=/work/x", b"x" * (8 << 20))[0], 404)

    def test_clients_that_hang_up(self):
        sid = self.scene()
        with socket.create_connection(("127.0.0.1", self.host.port)) as s:
            s.sendall(b"PUT /scenes/%s/api/files?path=/work/x HTTP/1.1\r\nHost: x\r\n"
                      b"Authorization: Bearer key-of-team-a\r\nContent-Length: 1000\r\n\r\nhalf" % sid.encode())
        with socket.create_connection(("127.0.0.1", self.host.port)) as s:
            s.sendall(b"GET /scenes/%s/api/slow?s=0.1 HTTP/1.1\r\nHost: x\r\n"
                      b"Authorization: Bearer key-of-team-a\r\n\r\n" % sid.encode())
        end = time.monotonic() + 5
        time.sleep(0.2)
        while self.host.scenes[sid].in_flight:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.01)
        self.assertEqual(self.health()["scenes"], 1)


class Strangers(HostTest):
    """Peers that show no key."""

    def closed_after(self, first, drip=b""):
        """Seconds until the host closes a connection that sends first, then drip again and again."""
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.host.port), timeout=0.05) as s:
            s.sendall(first)
            while time.monotonic() - t0 < 3:
                try:
                    if not s.recv(65536):
                        break
                except TimeoutError:
                    pass
                except ConnectionError:
                    break
                try:
                    s.sendall(drip)
                except OSError:
                    break
        return time.monotonic() - t0

    def test_the_key_has_to_come_soon(self):
        self.constant(KEY_WAIT_S=0.3)
        self.assertLess(self.closed_after(b""), 1)
        self.assertLess(self.closed_after(b"GET /health HTTP/1.1\r\nX: ", b"x"), 1)

    def test_a_refused_body_is_not_read_for_long(self):
        self.constant(DRAIN_S=0.6, STRANGER_DRAIN_S=0.2)
        put = b"PUT /scenes/mac-000000000000/api/files HTTP/1.1\r\nContent-Length: 9999999\r\n"
        for drip in (b"", b"x"):
            self.assertLess(self.closed_after(put + b"\r\n", drip), 0.5)
            self.assertLess(self.closed_after(put + b"Authorization: Bearer key-of-team-a\r\n\r\n", drip), 1)

    def test_a_connection_with_a_key_has_time(self):
        self.constant(KEY_WAIT_S=0.2)
        self.assertEqual(self.ask("GET", f"/scenes/{self.scene()}/api/slow?s=0.6"), (200, {"slept": True}))

    def test_all_connections_together_are_limited(self):
        self.constant(MAX_CONNECTIONS=2)
        sid = self.scene()
        with ThreadPoolExecutor(2) as pool:
            slow = [pool.submit(self.ask, "GET", f"/scenes/{sid}/api/slow?s=0.4") for _ in range(2)]
            while len(self.launcher.scenes[sid].requests) < 2:
                time.sleep(0.01)
            self.assertLess(self.closed_after(b""), 0.3)
            self.assertEqual([s.result()[0] for s in slow], [200, 200])
        self.assertEqual(self.health()["scenes"], 1)


class Starting(HostTest):
    def prepare(self):
        self.launcher.cleanup_error = RuntimeError("a process does not stop")
        self.served_early = None
        self.launcher.on_cleanup = self.knock

    def knock(self):
        with socket.socket() as s:
            s.settimeout(0.3)
            self.served_early = s.connect_ex(("127.0.0.1", self.host.port)) == 0

    def test_leftovers_are_removed_before_the_first_scene(self):
        self.assertEqual((self.launcher.calls, self.served_early), ([("cleanup", None)], False))
        self.assertEqual(self.open(), (503, {"reason": "leftovers of the last run are still there"}))
        self.launcher.cleanup_error, self.launcher.on_cleanup = None, lambda: None
        self.host.tick()
        self.scene()
        self.host.tick()
        self.assertEqual(self.launcher.calls.count(("cleanup", None)), 2)


class WarmingUp(HostTest):
    """The first scenes wait until the launcher has compiled what all of them need."""

    def prepare(self):
        self.constant(WARM_UP_RETRY_S=0.01)
        self.go, self.outcomes, start = threading.Event(), [], self.host.start
        self.addCleanup(self.go.set)
        self.host.start = lambda: start(self.warm_up)

    def warm_up(self):
        self.go.wait(10)
        if self.outcomes:
            raise self.outcomes.pop(0)

    def finish(self):
        self.go.set()
        end = time.monotonic() + 5
        while self.host.warming and time.monotonic() < end:
            time.sleep(0.01)

    def test_no_scene_before_the_end(self):
        health = self.health()
        self.assertEqual((health["accepting"], health["reason"]), (False, "the host is warming up"))
        self.assertEqual(self.open(), (503, {"reason": "the host is warming up"}))
        self.finish()
        self.assertEqual((self.health()["accepting"], self.health()["reason"]), (True, None))
        self.scene()

    def test_a_failure_is_logged_and_tried_again(self):
        self.outcomes = [RuntimeError("no Metal device")]
        self.finish()
        self.assertTrue(self.health()["accepting"])
        self.assertEqual(self.outcomes, [])
        self.assertTrue([l for l in self.log.lines if "no Metal device" in l])


class Stopping(HostTest):
    def test_shutdown_stops_every_scene_even_one_that_is_starting(self):
        up = self.scene()
        self.launcher.gate.clear()
        self.launcher.starting.clear()
        with ThreadPoolExecutor(1) as pool:
            opening = pool.submit(self.open)
            self.assertTrue(self.launcher.starting.wait(5))
            self.host.shutdown()
            self.assertEqual(self.stops(up), 1)
            self.launcher.gate.set()
            self.assertEqual(opening.result()[0], 503)
        self.assertEqual(self.launcher.scenes, {})



class Script(HostTest):
    """The real process: run as a script, with a scene.py that only takes notes."""

    def run_script(self, limit):
        """Starts it with a limit of open files; self.host.port leads to it from then on."""
        app = self.tmp / "app"
        app.mkdir()
        for name in ("bxhost.py", "limits.py"):
            (app / name).write_bytes((Path(bxhost.__file__).parent / name).read_bytes())
        (app / "scene.py").write_text(
            "import __main__, resource, threading\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "__main__.TICK_S = 0.1\n"
            "print('files', resource.getrlimit(resource.RLIMIT_NOFILE)[0], flush=True)\n"
            "class Api(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'[]')\n"
            "    def log_message(self, *a): pass\n"
            "class SeatbeltLauncher:\n"
            "    def __init__(self, config): pass\n"
            "    def start(self, sid, port, *a):\n"
            "        threading.Thread(target=HTTPServer(('127.0.0.1', port), Api).serve_forever, daemon=True).start()\n"
            "    def stop(self, sid): print('stopped', sid, flush=True)\n"
            "    def alive(self, sid): return True\n"
            "    def size_gb(self, sid): return 1\n"
            "    def cpu_renders(self): return 0\n"
            "    def cleanup(self): pass\n"
            "    def warm_up(self): pass\n"
            "    def close(self): print('closed', flush=True)\n"
            "class MacProbe:\n"
            "    def __init__(self, config): pass\n"
            "    def free_pct(self): return 80\n"
            "    def disk_gb(self): return 500\n"
            "    def isolation_problem(self): return None\n")
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        config = self.tmp / "host.json"
        config.write_text(json.dumps({**self.config, "port": port}))
        process = subprocess.Popen(
            ["/bin/sh", "-c", f'ulimit {limit} && exec "$@"', "sh", sys.executable, str(app / "bxhost.py"), str(config)],
            cwd="/", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        files = int(process.stdout.readline().split()[1])
        if "log_file" in self.config:
            end = time.monotonic() + 5
            while "listening" not in (Path(self.config["log_file"]).read_text() if Path(self.config["log_file"]).exists() else ""):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)
        else:
            self.assertIn("listening", process.stdout.readline())
        self.addCleanup(setattr, self.host, "port", self.host.port)
        self.host.port = port
        return process, files

    def test_sigterm(self):
        process, files = self.run_script("-Sn 256")
        self.assertGreaterEqual(files, 4096)
        sid = self.scene()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(10), 0)
        said = process.stdout.read()
        self.assertIn(f"stopped {sid}", said)
        self.assertTrue(said.endswith("closed\n"), said)

    def test_the_log_goes_to_a_file(self):
        file = self.tmp / "log/host.log"
        file.parent.mkdir()
        self.config["log_file"] = str(file)
        process, _ = self.run_script("-n 1024")
        sid = self.scene()
        process.send_signal(signal.SIGTERM)
        process.wait(10)
        self.assertIn(f"opened {sid}", file.read_text())
        self.assertNotIn("opened", process.stdout.read())

    def test_the_log_file_rotates(self):
        file = self.tmp / "host.log"
        with mock.patch.object(bxhost, "LOG_BYTES", 1000):
            handler = bxhost.log_handler(str(file))
        self.addCleanup(handler.close)
        for n in range(500):
            handler.emit(logging.LogRecord("bxhost", logging.INFO, "", 0, "line %d", (n,), None))
        self.assertEqual(sorted(p.name for p in self.tmp.glob("host.log*")), ["host.log"] + [f"host.log.{n}" for n in range(1, 5)])
        self.assertIn("line 499", file.read_text())

    def test_a_flood_without_a_key_closes_no_scene(self):
        self.run_script("-n 256")  # the hard limit too: it cannot be raised
        sid = self.scene()
        flood = []
        self.addCleanup(lambda: [s.close() for s in flood])
        for _ in range(400):
            flood.append(socket.create_connection(("127.0.0.1", self.host.port), timeout=5))
        end = time.monotonic() + 1.5  # many checks
        while time.monotonic() < end:
            t0 = time.monotonic()
            self.assertEqual(self.ask("GET", f"/scenes/{sid}")[0], 200)
            self.assertLess(time.monotonic() - t0, 1)
            time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
