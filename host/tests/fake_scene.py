"""Stand-ins for Blender in the tests of bxhost.py: a scene's HTTP server, a
launcher that starts it in this process, and a probe with settable numbers."""
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


class FakeScene:
    """The part of template/bridex_api.py and of the MCP server that the tests use."""

    def __init__(self, api_port, mcp_port):
        self.dir = Path(tempfile.mkdtemp())
        self.jobs = []
        self.files = {}  # path as the scene saw it -> file on disk
        self.requests = []  # (method, target, headers)
        self.more = threading.Event()  # lets /mcp send its second event
        self.killed = threading.Event()
        self.servers = []
        for port in (api_port, mcp_port):
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            server.daemon_threads = True
            server.scene = self
            threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
            self.servers.append(server)

    def die(self):
        """The process is gone, the host has not noticed yet."""
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.servers = []

    def stop(self):
        self.killed.set()
        self.die()
        self.more.set()
        shutil.rmtree(self.dir, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, body, code=200, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("X-Scene", "kept")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        scene = self.server.scene
        scene.requests.append((self.command, self.path, dict(self.headers)))
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        size = int(self.headers.get("Content-Length") or 0)
        if url.path == "/files" and self.command == "PUT":
            file = scene.dir / str(len(scene.files))
            with open(file, "wb") as f:
                while size > 0 and (data := self.rfile.read(min(size, 65536))):
                    f.write(data)
                    size -= len(data)
            scene.files[query["path"][0]] = file
            return self.reply({"ok": size == 0})
        if url.path == "/refuse":  # answers without reading the body, as bridex_api.py does
            self.close_connection = True
            return self.reply({"error": "absolute path required"}, 400)
        body = self.rfile.read(size)
        if url.path == "/files":
            file = scene.files[query["path"][0]]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file.stat().st_size))
            self.end_headers()
            with open(file, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 65536)
        elif url.path == "/health":
            self.reply({"ok": True})
        elif url.path == "/jobs":
            self.reply(scene.jobs)
        elif url.path == "/slow":
            if scene.killed.wait(float(query["s"][0])):
                self.close_connection = True  # died with the request
            else:
                self.reply({"slept": True})
        elif url.path == "/cut":  # promises more than it sends
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"half")
            self.close_connection = True
        elif url.path == "/mcp":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("mcp-session-id", "s1")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"d\r\ndata: first\n\n\r\n")
            scene.more.wait(10)
            self.wfile.write(b"e\r\ndata: second\n\n\r\n0\r\n\r\n")
        elif url.path == "/echo":
            self.reply(body, 201, "text/plain")
        else:
            self.reply({"error": "not found"}, 404)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


class FakeLauncher:
    def __init__(self):
        self.calls = []
        self.scenes = {}
        self.crashed = set()  # Blender ended, the servers of the scene still answer
        self.sizes = {}
        self.folders = {}  # GB on disk, or an exception
        self.renders = 0
        self.start_error = self.stop_error = self.cleanup_error = None
        self.on_cleanup = lambda: None
        self.gate = threading.Event()  # start() waits for it, like Blender getting ready
        self.gate.set()
        self.starting = threading.Event()

    def start(self, scene_id, api_port, mcp_port, blender_port):
        self.calls.append(("start", scene_id))
        self.starting.set()
        self.gate.wait(10)
        if self.start_error:
            raise self.start_error
        self.scenes[scene_id] = FakeScene(api_port, mcp_port)

    def stop(self, scene_id):
        self.calls.append(("stop", scene_id))
        if self.stop_error:
            raise self.stop_error
        if scene := self.scenes.pop(scene_id, None):
            scene.stop()

    def alive(self, scene_id):
        if scene_id not in self.scenes:
            raise KeyError(scene_id)
        return scene_id not in self.crashed

    def size_gb(self, scene_id):
        return self.sizes.get(scene_id, 1.0)

    def disk_gb(self, scene_id):
        self.calls.append(("disk_gb", scene_id))
        folder = self.folders.get(scene_id, 1.0)
        if isinstance(folder, Exception):
            raise folder
        return folder

    def cpu_renders(self):
        return self.renders

    def cleanup(self):
        self.calls.append(("cleanup", None))
        self.on_cleanup()
        if self.cleanup_error:
            raise self.cleanup_error


class FakeProbe:
    def __init__(self):
        self.free = 80.0
        self.disk = 500.0
        self.problem = None

    def free_pct(self):
        if isinstance(self.free, Exception):
            raise self.free
        return self.free

    def disk_gb(self):
        return self.disk

    def isolation_problem(self):
        if isinstance(self.problem, Exception):
            raise self.problem
        return self.problem
