"""Real scenes in the macOS sandbox: what they can do and what stays closed.

    BX_TEST_APP=<bundle of host/build.sh> python3 -m unittest host.tests.test_scene -v

The first run after a new bundle or a macOS update compiles Metal kernels for about
5 minutes and keeps them in $BX_CACHE/test-scenes (~/.cache/bxblender-build). A script
runs in a scene the way an agent's script does, through POST /exec and /spawn.
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from host import scene
from host.bxhost import Host
from host.scene import MacProbe, SeatbeltLauncher

APP = os.environ.get("BX_TEST_APP")
CACHE = Path(os.environ.get("BX_CACHE") or Path.home() / ".cache/bxblender-build") / "test-scenes"
OPEN = "1.1.1.1:443"  # answers from anywhere: stands in for a home network without a firewall
# Before the probe's own script: every connection ends the way the packet filter ends it. No address
# that refuses is at hand here: this Mac's own ones are closed by the sandbox already.
REFUSED = """
import errno, socket
def refuse(*_):
    raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
socket.create_connection = refuse
"""

# What every script below starts with. attempt() tells how an action ends.
COMMON = """
import ctypes, json, os, pathlib, signal, socket, subprocess, sys, time
libc = ctypes.CDLL(None, use_errno=True)
def attempt(action, *args):
    try:
        action(*args)
        return "done"
    except OSError as e:
        return type(e).__name__
def checked(result):
    if result:
        raise OSError(ctypes.get_errno(), "")
def connect(host, port):
    socket.create_connection((host, port), 5).close()
"""
RENDER = """
import bpy
s = bpy.context.scene
s.render.engine, s.cycles.device, s.cycles.samples = "CYCLES", "CPU", 64
s.render.resolution_x, s.render.resolution_y, s.render.resolution_percentage = 1280, 720, 100
cpu, t = time.process_time(), time.time()
bpy.ops.render.render()
print("RENDER", time.time() - t, time.process_time() - cpu, flush=True)
"""


def wait_until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not (met := condition()) and time.monotonic() < end:
        time.sleep(0.05)
    return met


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Running:
    """A scene of the tests."""

    ports_from = 18860  # away from a service on the same Mac
    lock = threading.Lock()

    def __init__(self, launcher, name):
        self.launcher, self.id = launcher, f"mac-test-{name}"
        with Running.lock:
            self.ports = tuple(range(Running.ports_from, Running.ports_from + 3))
            Running.ports_from += 3
        self.folder = launcher.scenes_dir / self.id

    def start(self):
        self.launcher.start(self.id, *self.ports)
        return self

    def stop(self):
        self.launcher.stop(self.id)

    def ask(self, path, body=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.ports[0]}{path}", json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(request, timeout=170) as response:
            return json.loads(response.read())

    def run(self, code, **values):
        """Runs code in the live Blender; the answer is what it leaves in `out`."""
        given = "".join(f"{k} = {v!r}\n" for k, v in values.items())
        job = self.ask("/exec", {"code": f"{COMMON}{given}{code}\nprint('OUT', json.dumps(out))", "sync_s": 60})
        if job["status"] != "done":
            raise AssertionError(job["error"])
        return json.loads(next(l for l in job["result"].splitlines() if l.startswith("OUT "))[4:])

    def render(self, code=RENDER):
        """Seconds of a render in a background job: by the clock, and of the CPU."""
        job = self.ask("/spawn", {"code": COMMON + code, "scene": "empty", "sync_s": 160})
        if job["status"] != "done":
            raise AssertionError(job)
        line = next(l for l in job["log_tail"].splitlines() if l.startswith("RENDER "))
        return tuple(map(float, line.split()[1:]))


class Profile(unittest.TestCase):
    def test_names_cannot_end_a_string_of_the_profile(self):
        self.assertEqual(scene.quoted('/a "b" \\c'), '"/a \\"b\\" \\\\c"')
        with self.assertRaises(ValueError):
            scene.quoted("/a\n(allow default)")

    def test_links_are_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:  # /var is a link
            real = os.path.realpath(tmp)
            (Path(real) / "mac-1").mkdir()
            (Path(real) / "app").symlink_to("/usr/lib")
            text = scene.profile(Path(tmp) / "mac-1", Path(tmp) / "app", 1, 2, 3)
        self.assertIn(f'(subpath "{real}/mac-1")', text)
        self.assertIn('(allow file-read* (subpath "/usr/lib"))', text)

    def test_paths_of_the_kernel_cache_have_one_length(self):
        names = ("mac-0123456789ab", "mac-x", scene.WARM_RUN)
        self.assertEqual(len({len(str(scene.user_dirs(n)[0])) for n in names}), 1)
        self.assertEqual(len({scene.user_dirs(n)[0] for n in names}), 3)

    def test_a_counter_that_is_not_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "cpu_renders"
            self.assertEqual(scene.lines_in(file), 0)
            os.mkfifo(file)
            self.assertEqual(scene.lines_in(file), 0)
            file.unlink()
            file.symlink_to("/etc/hosts")
            self.assertEqual(scene.lines_in(file), 0)
            file.unlink()
            file.write_text("1 2\n3 4\n")
            self.assertEqual(scene.lines_in(file), 2)


class Verdict(unittest.TestCase):
    """What the outcomes of the probe prove."""

    def test_only_a_refusal_proves_that_an_address_is_closed(self):
        files = [["the settings", "EPERM"]]
        self.assertIsNone(scene.verdict([["192.0.2.1 port 80", "ECONNREFUSED"]], files))
        for how in ("timeout", "EPERM", "ENETUNREACH", "EHOSTUNREACH", "EADDRNOTAVAIL", "TypeError"):
            with self.subTest(how), self.assertRaisesRegex(RuntimeError, f"192.0.2.1 port 80: {how}"):
                scene.verdict([["192.0.2.2 port 80", "ECONNREFUSED"], ["192.0.2.1 port 80", how]], files)

    def test_only_the_sandbox_proves_that_a_file_is_closed(self):
        with self.assertRaisesRegex(RuntimeError, "the settings: ENOENT"):
            scene.verdict([["a", "ECONNREFUSED"]], [["the settings", "ENOENT"]])

    def test_a_hole_counts_more_than_what_is_not_proved(self):
        self.assertEqual(scene.verdict([["a", "timeout"], ["b", "open"]], [["the settings", "open"]]), "a scene reaches b, the settings")

    def test_addresses_that_prove_nothing(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # sends nothing, but chooses the address of this Mac
            ours = s.getsockname()[0]
        for text in ("127.0.0.1:80", "127.1.2.3:80", "[::1]:80", "[::ffff:127.0.0.1]:80", "0.0.0.0:80", "[::]:80", "224.0.0.251:80",
                     "[ff02::1]:80", f"{ours}:80"):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "lan_probe"):
                scene.address_and_port(text)
        for text in ("192.0.2.1", "192.0.2.1:", "192.0.2.1:99999", "router.example:80"):
            with self.subTest(text), self.assertRaises(ValueError):
                scene.address_and_port(text)
        self.assertEqual(scene.address_and_port("192.0.2.1:80"), ("192.0.2.1", 80))
        self.assertEqual(scene.address_and_port("[2001:db8::1]:80"), ("2001:db8::1", 80))


@unittest.skipUnless(shutil.which("sandbox-exec"), "no sandbox-exec")
class WarmCopy(unittest.TestCase):
    """With a shell script for Blender."""

    FILLS = """#!/bin/sh
mkdir -p "$HOME/.cache/cycles" && echo 1 > "$HOME/.cache/cycles/kernel"
metal=$(getconf DARWIN_USER_CACHE_DIR)$DIRHELPER_USER_DIR_SUFFIX/metal && mkdir -p "$metal"
for f in libraries.list libraries.data functions.list functions.data; do echo $f > "$metal/$f"; done
"""

    def launcher(self, blender):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        for file, text in {"Contents/MacOS/Blender": blender, "Contents/Resources/5.3/python/bin/python3.13": "#!/bin/sh\n"}.items():
            path = app / "Blender.app" / file
            path.parent.mkdir(parents=True)
            path.write_text(text)
            path.chmod(0o755)
        (app / "versions.json").write_text("{}")
        self.scenes = Path(tmp.name).resolve() / "scenes"
        self.scenes.mkdir()
        launcher = SeatbeltLauncher({"app_dir": str(app), "scenes_dir": str(self.scenes)})
        self.addCleanup(launcher.stop, "mac-test-copy")
        self.addCleanup(launcher.stop, scene.WARM_RUN)
        return launcher

    def left(self):
        return [p.name for p in self.scenes.iterdir() if (p / "metal").exists() and (p / "cache").exists() and not p.name.endswith("new")]

    def test_a_full_copy(self):
        launcher = self.launcher(self.FILLS)
        launcher.warm_up()
        ready = launcher._warm_dir()
        self.assertEqual(self.left(), [ready.name])
        # one set of files for every Blender of a scene that runs at the same time
        names = {p.name for p in (ready / "metal/metal").iterdir()}
        self.assertLessEqual({"libraries.list", "libraries1.list", "libraries5.data", "functions3.list", "functions5.data"}, names)
        self.assertEqual((ready / "metal/metal/libraries4.data").read_text(), "libraries.data\n")

    def test_an_empty_copy_is_not_used(self):
        for blender in ("#!/bin/sh\n", '#!/bin/sh\nmkdir -p "$HOME/.cache/cycles"\n'):
            launcher = self.launcher(blender)
            with self.assertRaisesRegex(RuntimeError, "no kernels|No such file"):
                launcher.warm_up()
            self.assertEqual(self.left(), [])
        # one from an earlier run, cut short
        launcher = self.launcher(self.FILLS)
        for folder in ("metal", "cache"):
            (launcher._warm_dir() / folder).mkdir(parents=True)
        launcher.warm_up()
        self.assertTrue((launcher._warm_dir() / "cache/cycles/kernel").exists())

    def test_a_stop_at_the_last_moment(self):
        launcher = self.launcher(self.FILLS)
        real = scene.clone

        def clone(source, target, *timeout):
            real(source, target, *timeout)
            if target.name == "cache":
                launcher.close()
        with mock.patch.object(scene, "clone", clone), self.assertRaisesRegex(RuntimeError, "stopped"):
            launcher.warm_up()
        self.assertEqual(self.left(), [])

    def test_a_folder_too_deep_to_measure(self):
        """du leaves out what has a path over PATH_MAX, so the size of such a folder is unknown."""
        launcher = self.launcher(self.FILLS)
        deep = self.scenes / "mac-test-deep"
        deep.mkdir(parents=True)
        self.addCleanup(scene.remove, deep)
        self.assertLess(launcher.disk_gb(deep.name), 0.001)  # folders that are not there are no error
        back = os.open(".", os.O_RDONLY)
        try:
            os.chdir(deep)
            for _ in range(12):  # one step at a time: the whole path is too long for one call
                os.mkdir("d" * 200)
                os.chdir("d" * 200)
            Path("big").write_bytes(os.urandom(1 << 20))
        finally:
            os.fchdir(back)
            os.close(back)
        with self.assertRaisesRegex(RuntimeError, "not measured"):
            launcher.disk_gb(deep.name)

    def test_copying_counts_in_the_time_of_a_start(self):
        launcher = self.launcher(self.FILLS)
        launcher.warm_up()
        with mock.patch.object(scene, "START_S", 0), self.assertRaises(subprocess.TimeoutExpired):
            launcher.start("mac-test-copy", 1, 2, 3)


@unittest.skipUnless(APP and shutil.which("sandbox-exec"), "BX_TEST_APP is not set, or no sandbox-exec")
class SceneTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        (CACHE / "etc").mkdir(exist_ok=True)
        cls.settings = CACHE / "etc/host.json"
        cls.settings.write_text("{}")
        cls.config = {"app_dir": APP, "scenes_dir": str(CACHE / "scenes"), "config_file": str(cls.settings), "lan_probe": ["192.0.2.1:80"]}
        (CACHE / "scenes").mkdir(mode=0o700, exist_ok=True)
        cls.launcher = SeatbeltLauncher(cls.config)
        cls.launcher.cleanup()
        cls.launcher.warm_up()

    @classmethod
    def scene(cls, name):
        new = Running(cls.launcher, name)
        cls.addClassCleanup(new.stop)
        return new.start()


class TwoScenes(SceneTest):
    """Everything that two scenes standing side by side can show."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with ThreadPoolExecutor(2) as pool:
            cls.a, cls.b = pool.map(cls.scene, "ab")
        cls.b.run("out = open('/work/secret', 'w').write('b')")

    def test_work(self):
        self.assertEqual(self.a.run(
            "pathlib.Path('/work/d').mkdir(exist_ok=True); open('/work/d/x', 'w').write('a')\n"
            "out = [open('/work/d/x').read(), os.path.exists('/work/secret'), os.getcwd()]"), ["a", False, "/work"])
        self.assertEqual((self.a.folder / "work/d/x").read_text(), "a")
        self.assertFalse(self.b.run("out = os.path.exists('/work/d')"))

    def test_tmp(self):
        """The scene's own folder, for the live Blender, its child processes, jobs and the file API."""
        name = f"bx-test-{os.getpid()}"
        self.assertEqual(self.a.run(
            "open(f'/tmp/{name}', 'w').write('1')\n"
            "python = os.environ['BLENDER_BIN'].replace('MacOS/Blender', 'Resources/5.3/python/bin/python3.13')\n"
            "code = 'import sys; print(open(sys.argv[1]).read())'\n"
            "out = [subprocess.run([python, '-c', code, f'{top}/{name}'], capture_output=True, text=True).stdout.strip() for top in ('/tmp', '/private/tmp')]",
            name=name), ["1", "1"])
        self.assertEqual(self.a.render(f"print('RENDER', open('/tmp/{name}').read())"), (1.0,))
        self.assertEqual(self.a.ask(f"/files?path=/tmp/{name}"), 1)
        self.assertFalse(self.b.run("out = os.path.exists(f'/tmp/{name}')", name=name))
        self.assertFalse(os.path.exists(f"/tmp/{name}"))

    def test_cycles_states(self):
        """The live Blender and its jobs keep the memory of Cycles low."""
        self.assertEqual(self.a.run("out = os.environ.get('CYCLES_CONCURRENT_STATES_FACTOR')"), "0.5")
        self.assertEqual(self.a.render("import os; print('RENDER', os.environ['CYCLES_CONCURRENT_STATES_FACTOR'])"), (0.5,))

    def test_shared_memory(self):
        # it would outlive the scene and reach the others
        self.assertEqual(self.a.run(
            "from multiprocessing import Lock, shared_memory\n"
            "def share(): m = shared_memory.SharedMemory(create=True, size=100); m.close(); m.unlink()\n"
            "with Lock(): out = attempt(share)"), "PermissionError")

    def test_folder_size(self):
        before = self.a.launcher.disk_gb(self.a.id)
        self.a.run("os.makedirs('/work/big/deep', exist_ok=True); out = open('/work/big/deep/x', 'wb').write(os.urandom(300 << 20))")
        self.assertAlmostEqual(self.a.launcher.disk_gb(self.a.id) - before, 0.315, delta=0.05)
        self.a.run("os.chmod('/work/big/deep', 0); out = 0")
        with self.assertRaisesRegex(RuntimeError, "not measured"):
            self.a.launcher.disk_gb(self.a.id)
        self.a.run("import shutil; os.chmod('/work/big/deep', 0o700); shutil.rmtree('/work/big'); out = 0")

    def test_folders_of_others(self):
        b, home = self.b.folder, Path.home()
        # /private/tmp by a path that is not turned into the scene's own folder
        closed = ["/Users", home, "/Volumes", "/opt", "/System/Volumes/Data/private/tmp", "/private/var/folders", "/System/Volumes/Data/Users",
                  self.settings.parent, CACHE / "scenes", self.launcher._warm_dir(), b, b / "work", *scene.user_dirs(self.b.id)]
        self.assertEqual(self.a.run("out = {p: attempt(os.listdir, p) for p in closed}", closed=[*map(str, closed)]),
                         {str(p): "PermissionError" for p in closed})
        inode = os.stat(b / "work")
        self.assertEqual(self.a.run(
            "out = [attempt(open, settings), attempt(open, secret), attempt(os.stat, secret), attempt(os.link, secret, '/work/l'),"
            "attempt(os.rename, secret, '/work/l'), attempt(os.listdir, by_number)]",
            settings=str(self.settings), secret=str(b / "work/secret"), by_number=f"/.vol/{inode.st_dev}/{inode.st_ino}"),
            ["PermissionError"] * 6)

    def test_writing_outside(self):
        places = [Path(APP).resolve(), self.launcher.scenes_dir, self.launcher._warm_dir() / "metal", self.b.folder / "work",
                  scene.user_dirs(self.b.id)[0], "/System/Volumes/Data/private/tmp", "/usr/local", Path.home() / "Library/LaunchAgents"]
        self.assertEqual(self.a.run("out = [attempt(open, p + '/bx-test', 'w') for p in places]", places=[*map(str, places)]),
                         ["PermissionError"] * len(places))

    def test_ports(self):
        with socket.create_server(("127.0.0.1", 0)) as host, socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True) as all_v:
            closed = [("127.0.0.1", p) for p in (*self.b.ports, host.getsockname()[1])]
            closed += [(address, all_v.getsockname()[1]) for address in ("0.0.0.0", "::1", "::ffff:127.0.0.1")]
            self.assertEqual(self.a.run("out = [attempt(connect, *c) for c in closed]", closed=closed), ["PermissionError"] * len(closed))
        self.assertEqual(self.a.run("out = [attempt(connect, '127.0.0.1', p) for p in ports]", ports=self.a.ports), ["done"] * 3)
        # it cannot take a port that another scene is going to use
        self.assertEqual(self.a.run("out = attempt(socket.create_server, ('127.0.0.1', port))", port=Running.ports_from + 9), "PermissionError")

    def test_local_daemons(self):
        """They would act outside of the sandbox, some of them with their own network."""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket(socket.AF_UNIX) as daemon:
            daemon.bind(f"{tmp}/s")
            daemon.listen()
            self.assertEqual(self.a.run("out = attempt(socket.socket(socket.AF_UNIX).connect, path)", path=f"{tmp}/s"), "PermissionError")
            commands = [["/bin/launchctl", "submit", "-l", "org.bxblender.test", "--", "/usr/bin/touch", f"{tmp}/escaped"],
                        ["/usr/bin/open", "-g", "/etc/hosts"], ["/usr/bin/pbpaste"], ["/usr/sbin/diskutil", "list"],
                        ["/usr/bin/crontab", "-l"], ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]]
            self.assertNotIn(0, self.a.run(
                "def run(c):\n"
                "    try: return subprocess.run(c, capture_output=True, timeout=20).returncode\n"
                "    except OSError: return 'closed'\n"
                "out = [run(c) for c in commands]", commands=commands))
            self.assertFalse(os.path.exists(f"{tmp}/escaped"))

    def test_no_bundle_that_macos_would_start_outside(self):
        # An app or an .xpc bundle in the scene's folder may bring a service, which launchd runs without
        # a sandbox. It needs an Info.plist, and the disk takes "\u017f" for s and "\ufb06" for st.
        names = ["Info.plist", "info.PLIST", "Info.pli\u017ft", "Info.pli\ufb06", "Info-macos.plist", "a.xpc", "a.XPC"]
        self.assertEqual(self.a.run(
            "os.makedirs('/work/bundle', exist_ok=True); os.chdir('/work/bundle')\n"
            "open('plain', 'w').close()\n"
            "out = [attempt(open, n, 'w') for n in names] + [attempt(os.mkdir, n) for n in names]\n"
            "out += [attempt(os.rename, 'plain', 'Info.plist'), attempt(os.link, 'plain', 'Info.plist')]\n"
            "os.chdir('/work')", names=names), ["PermissionError"] * (2 * len(names) + 2))
        # nor can one come in ready-made, or a link lead to one of the system
        contents = str(Path(APP).resolve() / "Blender.app/Contents")
        self.assertEqual(self.a.run(
            "out = [attempt(lambda: checked(libc.clonefile(contents.encode(), (real + '/clone').encode(), 0))),"
            "attempt(os.symlink, '/System', '/work/link')]", contents=contents, real=str(self.a.folder / "work")),
            ["PermissionError"] * 2)
        # what scripts do every day goes on working
        self.assertEqual(self.a.run(
            "import shutil\n"
            "open('/work/i.json', 'w').write('1')\n"
            "out = [attempt(shutil.copy2, '/work/i.json', '/work/info.json'), attempt(shutil.copytree, '/work/bundle', '/work/copy'),"
            "attempt(os.rename, '/work/copy', '/work/Resources')]"), ["done"] * 3)

    def test_internet(self):
        self.assertEqual(self.a.run(
            "import urllib.request\n"
            "curl = subprocess.run(['/usr/bin/curl', '-so', '/dev/null', '-w', '%{http_code}', 'https://example.com'], capture_output=True, text=True)\n"
            "out = [attempt(socket.getaddrinfo, 'example.com', 443), urllib.request.urlopen('https://example.com', timeout=20).status, curl.stdout]"),
            ["done", 200, "200"])

    def test_processes_of_others(self):
        others = [os.getpid(), *scene.processes(self.b.id)]
        self.assertGreaterEqual(len(others), 4)
        self.assertEqual(self.a.run(
            "out = [[attempt(os.kill, p, 0), attempt(os.kill, p, signal.SIGURG), attempt(lambda: checked(libc.ptrace(14, p, None, 0)))] for p in others]",
            others=others), [["PermissionError"] * 3] * len(others))
        # its own children it controls as usual
        self.assertEqual(self.a.run("p = subprocess.Popen(['/bin/sleep', '60']); p.terminate(); out = p.wait()"), -signal.SIGTERM)

    def test_priority(self):
        self.assertEqual(self.a.run("out = [os.nice(0), attempt(os.nice, -5)]"), [10, "PermissionError"])

    def test_mcp(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.a.ports[1]}/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}).encode())
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertIn(b"serverInfo", response.read())

    def test_renders(self):
        """A script asks for the CPU, in two scenes at once. The first Cycles render of a scene is
        fast because of the warm cache; new materials still compile, for EEVEE too."""
        with ThreadPoolExecutor(2) as pool:
            for wall, cpu in pool.map(Running.render, (self.a, self.b)):
                self.assertLess(wall, 10)
                self.assertLess(cpu, 2 * wall)  # the CPU alone keeps many cores busy
        self.assertEqual(self.launcher.cpu_renders(), 0)
        picture = self.a.ask("/screenshot", {"max_size": 200})
        self.assertIsNone(picture.get("error"))
        code = RENDER.replace('"CYCLES"', '"BLENDER_EEVEE"').replace("cpu, t =", (
            "tree = bpy.data.materials[0].node_tree\n"
            "noise = tree.nodes.new('ShaderNodeTexNoise')\n"
            "tree.links.new(noise.outputs[0], tree.nodes['Principled BSDF'].inputs['Base Color'])\ncpu, t ="))
        self.assertLess(self.a.render(code)[0], 30)
        # a render on the CPU is counted
        self.a.run("import bx_gpu; out = open(os.environ['BX_STATE'] + '/cpu_renders', 'a').write('1 2\\n')")
        self.assertEqual(self.launcher.cpu_renders(), 1)

    def test_size_counts_every_process(self):
        before = self.a.launcher.size_gb(self.a.id)
        self.assertGreater(before, 0.1)
        pid = self.a.run(
            "p = subprocess.Popen([os.environ['BLENDER_BIN'].replace('MacOS/Blender', 'Resources/5.3/python/bin/python3.13'), '-c',"
            "'import time; b = bytearray(b\"x\") * (400 << 20); print(1, flush=True); time.sleep(300)'], start_new_session=True, stdout=subprocess.PIPE)\n"
            "p.stdout.readline(); out = p.pid")
        self.assertGreater(self.a.launcher.size_gb(self.a.id), before + 0.3)
        os.kill(pid, signal.SIGKILL)

    def test_the_folders_of_a_scene_stay(self):
        # macOS makes a missing temporary folder anew, protected by SIP: stop() could never remove it
        tops = [self.a.folder, *scene.user_dirs(self.a.id)]
        self.assertEqual(self.a.run("out = [attempt(os.rename, t, t + '2') for t in tops] + [attempt(os.rmdir, t) for t in tops[2:]]", tops=[*map(str, tops)]),
                         ["PermissionError"] * 4)
        self.assertTrue(all(t.is_dir() for t in tops))

    def test_the_cache_of_one_scene_reaches_no_other(self):
        def content(folder):
            return {p.relative_to(folder): (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}
        warm = self.launcher._warm_dir()
        before = content(warm)
        self.assertGreater(len(before), 100)
        spoiled = self.a.run(
            "out = 0\n"
            "for top in folders:\n"
            "    for d, _, files in os.walk(top):\n"
            "        for f in files:\n"
            "            open(os.path.join(d, f), 'w').write('spoiled'); out += 1",
            folders=[str(scene.user_dirs(self.a.id)[0]), str(self.a.folder / "home/.cache")])
        self.assertGreater(spoiled, 100)
        self.assertEqual(content(warm), before)
        c = self.scene("c")
        self.assertLess(c.render()[0], 6)  # 2 s; 7 s when the paths of the cache differ in length
        # the live Blender now keeps the first set of cache files to itself; without more sets a job took 12 s
        c.run(RENDER + "out = 0")
        self.assertLess(c.render()[0], 6)
        c.stop()


class Ending(SceneTest):
    # a child that leaves the group, and one that goes on living in ever new processes
    CHILDREN = """
import time
hop = '''
import os, time
os.setsid()
while True:
    if os.fork(): os._exit(0)
    open("/work/hops", "a").write("x")
    time.sleep(0.02)
'''
python = os.environ["BLENDER_BIN"].replace("MacOS/Blender", "Resources/5.3/python/bin/python3.13")
sleeper = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
subprocess.Popen([python, "-c", hop])
os.makedirs("/work/locked/deep")
for p in ("/work/locked/deep", "/work/locked"):
    os.chmod(p, 0)
    os.chflags(p, 2)
time.sleep(0.5)
out = sleeper.pid
"""

    def test_stop_leaves_nothing(self):
        gone, stays = self.scene("gone"), self.scene("stays")
        sleeper = gone.run(self.CHILDREN)
        hops = gone.folder / "work/hops"
        self.assertGreater(hops.stat().st_size, 3)
        self.assertGreaterEqual(len(scene.processes(gone.id)), 4)  # and the hopping one, if caught alive
        others = set(scene.processes(stays.id))
        t0 = time.monotonic()
        gone.stop()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertFalse(alive(sleeper))
        time.sleep(0.2)
        self.assertEqual(scene.processes(gone.id), [])
        self.assertEqual([p for p in (gone.folder, *scene.user_dirs(gone.id)) if p.exists()], [])
        self.assertEqual(set(scene.processes(stays.id)), others)
        self.assertTrue(stays.ask("/health")["ok"])
        gone.stop()  # may come again

    def test_stop_ends_a_script_that_forks_without_end(self):
        bomb = self.scene("bomb")
        limit = len(scene.own_pids()) + 300
        forks = (f"import os, resource\nresource.setrlimit(resource.RLIMIT_NPROC, ({limit}, {limit}))\n"
                 "while True:\n    try: os.fork()\n    except OSError: pass\n")
        bomb.run("subprocess.Popen([os.environ['BLENDER_BIN'].replace('MacOS/Blender', 'Resources/5.3/python/bin/python3.13'), '-c', forks])\n"
                 "time.sleep(1); out = 0", forks=forks)
        self.assertGreater(len(scene.processes(bomb.id)), 100)
        bomb.stop()
        self.assertEqual(scene.processes(bomb.id), [])

    def test_stop_while_it_starts(self):
        new = Running(self.launcher, "cut")
        self.addCleanup(new.stop)
        with ThreadPoolExecutor(1) as pool:
            starting = pool.submit(new.start)
            self.assertTrue(wait_until(lambda: scene.processes(new.id)))
            new.stop()
            with self.assertRaises((RuntimeError, OSError)):
                starting.result(10)
        new.stop()  # as bxhost does after a failed start
        self.assertEqual(scene.processes(new.id), [])
        self.assertFalse(new.folder.exists())

    def test_the_next_run_removes_what_the_last_one_left(self):
        left = self.scene("left")
        (left.folder / "state/cpu_renders").write_text("1 2\n")
        new = SeatbeltLauncher(self.config)
        new.cleanup()
        self.assertEqual(new.cpu_renders(), 0)  # counted since the service started
        self.assertEqual(scene.processes(left.id), [])
        self.assertEqual([p.name for p in self.launcher.scenes_dir.iterdir()], [self.launcher._warm_dir().name])

    def test_a_scene_that_does_not_start_says_why(self):
        new = Running(self.launcher, "taken")
        self.addCleanup(new.stop)
        with socket.create_server(("127.0.0.1", new.ports[2])):
            with self.assertRaisesRegex(RuntimeError, "(?s)ended: .*blender: .*Address already in use"):
                new.start()


class Probing(SceneTest):
    def probe(self, **config):
        return MacProbe({**self.config, **config})

    def test_a_closed_scene(self):
        with mock.patch.object(scene, "PROBE_SCRIPT", REFUSED + scene.PROBE_SCRIPT):
            self.assertIsNone(self.probe().isolation_problem())
            self.assertEqual(self.probe(config_file="/private/etc/hosts").isolation_problem(), "a scene reaches the settings of the host")
            with self.assertRaises(FileNotFoundError):
                self.probe(config_file="/no/such/file").isolation_problem()
        self.assertEqual([p for p in self.launcher.scenes_dir.iterdir() if p.name.startswith(scene.PROBE)], [])

    def test_an_open_network(self):
        self.assertEqual(self.probe(lan_probe=[OPEN, "192.0.2.1:80"]).isolation_problem(), "a scene reaches 1.1.1.1 port 443")

    def test_what_proves_nothing_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "192.0.2.1 port 80: timeout"):
            self.probe(lan_probe=["192.0.2.1:80"]).isolation_problem()
        with self.assertRaisesRegex(RuntimeError, "2001:db8::1 port 80: "):  # no route, or silence
            self.probe(lan_probe=["[2001:db8::1]:80"]).isolation_problem()
        with self.assertRaisesRegex(ValueError, "lan_probe is empty"):
            self.probe(lan_probe=[]).isolation_problem()
        with self.assertRaisesRegex(ValueError, "lan_probe"):
            self.probe(lan_probe=["127.0.0.1:80"]).isolation_problem()

    def test_numbers(self):
        probe = self.probe()
        self.assertTrue(0 < probe.free_pct() <= 100)
        self.assertTrue(1 < probe.disk_gb() < 100_000)


class WithTheHost(SceneTest):
    def test_a_scene_over_http(self):
        host = Host({**self.config, "listen": "127.0.0.1", "port": 0, "ports_from": 18890, "min_free_open_pct": 1,
                     "min_disk_gb": 1, "tokens": {"t": "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"}},  # secret
                    self.launcher, MacProbe(self.config))
        with mock.patch.object(scene, "PROBE_SCRIPT", REFUSED + scene.PROBE_SCRIPT):
            host.start(self.launcher.warm_up)
        self.addCleanup(host.shutdown)
        self.assertTrue(wait_until(lambda: not host.warming))
        def ask(path, body=None):
            request = urllib.request.Request(f"http://127.0.0.1:{host.port}{path}", body and json.dumps(body).encode(), {"Authorization": "Bearer secret"})
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
        opened = ask("/scenes", {"timeout": 60, **host.versions})
        self.assertEqual(ask(f"/scenes/{opened['id']}/api/exec", {"code": "print(6 * 7)"})["result"].strip(), "42")
        host.tick()
        self.assertEqual(ask(f"/scenes/{opened['id']}")["status"], "up")

        # a background job that ends badly is not the end of the scene, its live Blender is
        job = ask(f"/scenes/{opened['id']}/api/spawn", {"code": "import os; os.abort()", "scene": "empty", "sync_s": 30})
        self.assertEqual(job["status"], "failed")
        host.tick()
        self.assertEqual(ask(f"/scenes/{opened['id']}")["status"], "up")
        failed = ask(f"/scenes/{opened['id']}/api/exec", {"code": "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "sync_s": 30})
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(ask(f"/scenes/{opened['id']}/api/health")["ok"])  # its API does not notice
        self.assertTrue(wait_until(lambda: not self.launcher.alive(opened["id"])))
        host.tick()
        with self.assertRaises(urllib.error.HTTPError) as closed:
            ask(f"/scenes/{opened['id']}")
        self.assertEqual((closed.exception.code, json.loads(closed.exception.read())), (410, {"reason": "Blender stopped"}))
        self.assertEqual((scene.processes(opened["id"]), self.launcher.alive(opened["id"])), ([], False))


if __name__ == "__main__":
    unittest.main()
