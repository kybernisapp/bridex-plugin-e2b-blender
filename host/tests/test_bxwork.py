"""bxwork.dylib: every process of a scene sees its own folders as /work and /tmp.

    BX_TEST_PYTHON=<python3.13 of the bundle> python3 -m unittest host.tests.test_bxwork -v

The interpreter must be the re-signed one: macOS drops DYLD_INSERT_LIBRARIES for
a binary with a hardened runtime, and for everything in /bin and /usr/bin.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[1]
PYTHON = os.environ.get("BX_TEST_PYTHON")

# prints how many mounted volumes Foundation lists: Blender asks the same at start
VOLUMES = """
#import <Foundation/Foundation.h>
int main(void) {
    NSArray *v = [[NSFileManager defaultManager] mountedVolumeURLsIncludingResourceValuesForKeys:nil options:0];
    printf("%lu\\n", v ? (unsigned long)v.count : 999);
}
"""


def clang(*args):
    subprocess.run(["clang", *map(str, args)], check=True)


@unittest.skipUnless(PYTHON, "BX_TEST_PYTHON is not set")
class BxWork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.build = Path(tmp.name)
        cls.lib = cls.build / "bxwork.dylib"
        clang("-dynamiclib", "-Wall", "-Wextra", "-Werror", "-lobjc", "-o", cls.lib, HOST / "bxwork.c")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # not resolved: /var/folders is a link to /private/var/folders, and the real
        # path must turn back into /work all the same
        self.tmp = Path(tmp.name)
        for scene in "ab":
            (self.tmp / scene / "work").mkdir(parents=True)
            (self.tmp / scene / "tmp").mkdir()
        self.work, self.own_tmp = self.tmp / "a/work", self.tmp / "a/tmp"

    def run_with(self, code, says="", **env):
        env = {**os.environ, "DYLD_INSERT_LIBRARIES": str(self.lib), **{k: str(v) for k, v in env.items()}}
        r = subprocess.run([PYTHON, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, says))
        return r.stdout.strip()

    def run_py(self, code):
        return self.run_with(code, BX_WORK=self.work, BX_TMP=self.own_tmp)

    def test_a_file_lands_in_the_scene_folder(self):
        self.assertEqual(self.run_py("open('/work/x','w').write('1'); print(open('/work/x').read())"), "1")
        self.assertEqual((self.work / "x").read_text(), "1")

    def test_paths_come_back_as_work(self):
        self.assertEqual(self.run_py("import os; os.chdir('/work'); print(os.getcwd())"), "/work")
        self.assertEqual(self.run_py("import os; os.makedirs('/work/d/e'); print(os.path.realpath('/work/d/e'))"), "/work/d/e")
        # Python resolves links by itself, C code calls realpath()
        self.assertEqual(self.run_py(
            "import ctypes; c = ctypes.CDLL(None); b = ctypes.create_string_buffer(1024);"
            "c.realpath(b'/work/d/../d/e', b); print(b.value.decode())"), "/work/d/e")
        self.assertEqual(self.run_py(
            "import fcntl, os; f = os.open('/work/d', os.O_RDONLY);"
            "print(fcntl.fcntl(f, fcntl.F_GETPATH, bytes(1024)).rstrip(b'\\0').decode())"), "/work/d")
        self.assertEqual(self.run_py(
            "import os; os.symlink('/work/d', '/work/l'); print(os.readlink('/work/l'), os.path.realpath('/work/l/e'))"),
            "/work/d /work/d/e")

    def test_other_paths_are_left_alone(self):
        self.assertEqual(self.run_py("import os; print(os.path.exists('/workshop'))"), "False")
        (self.tmp / "a/work2").mkdir()
        other = os.path.realpath(self.tmp / "a/work2")
        self.assertEqual(self.run_py(f"import os; os.chdir({other!r}); print(os.getcwd())"), other)

    def test_tmp_is_the_scenes_own(self):
        name = f"bx-test-{os.getpid()}"
        self.assertEqual(self.run_py(
            "import os, subprocess, sys\n"
            f"open('/tmp/{name}', 'w').write('1')\n"
            "child = 'import sys; print(open(sys.argv[1]).read())'\n"
            f"for p in ('/tmp/{name}', '/private/tmp/{name}'):\n"
            "    print(open(p).read(), subprocess.run([sys.executable, '-c', child, p], capture_output=True, text=True).stdout.strip())\n"
            f"print('{name}' in os.listdir('/tmp'), os.path.exists('/tmpfoo'), os.path.exists('/private/tmpfoo'))"),
            "1 1\n1 1\nTrue False False")
        self.assertEqual((self.own_tmp / name).read_text(), "1")
        self.assertFalse(os.path.exists(f"/private/tmp/{name}"))
        self.assertEqual(self.run_with(f"import os; print(os.path.exists('/tmp/{name}'))", BX_WORK=self.tmp / "b/work", BX_TMP=self.tmp / "b/tmp"), "False")

    def test_tmp_comes_back_as_tmp(self):
        self.assertEqual(self.run_py(
            "import ctypes, os, tempfile; os.chdir('/tmp'); print(os.getcwd());"
            "c = ctypes.CDLL(None); b = ctypes.create_string_buffer(1024); c.realpath(b'/private/tmp/.', b); print(b.value.decode());"
            "f, p = tempfile.mkstemp(dir='/tmp'); print(p.startswith('/tmp/'), os.path.exists(p));"
            "t = ctypes.create_string_buffer(b'/private/tmp/t-XXXXXX'); c.mkstemp(t);"
            "print(t.value.startswith(b'/private/tmp/t-'), os.path.exists(t.value))"), "/tmp\n/tmp\nTrue True\nTrue True")

    def test_moving_between_the_two(self):
        self.assertEqual(self.run_py(
            "import os, shutil; open('/work/x', 'w').write('1'); os.rename('/work/x', '/tmp/x'); shutil.move('/tmp/x', '/work/y'); print(os.listdir('/work'), os.listdir('/tmp'))"),
            "['y'] []")

    def test_without_bx_tmp_nothing_changes(self):
        self.assertEqual(self.run_with("import os; print(os.stat('/tmp').st_ino)", BX_WORK=self.work), str(os.stat("/tmp").st_ino))

    def test_doubled_slashes(self):
        # what os.path.join and string sums of scripts make
        self.assertEqual(self.run_py(
            "import os; open('//work//x', 'w').write('1'); open('///tmp/y', 'w').write('2'); open('/private//tmp/z', 'w').write('3');"
            "print(os.listdir('/work'), sorted(os.listdir('/tmp')))"), "['x'] ['y', 'z']")

    def test_an_unusable_folder_is_reported(self):
        gone = self.tmp / "gone"
        self.assertEqual(self.run_with("print(1)", BX_WORK=gone, BX_TMP=self.own_tmp,
                                       says=f"bxwork: /work is not redirected, BX_WORK={gone} is not usable\n"), "1")
        self.assertEqual(self.run_with("print(1)", BX_WORK=self.work, BX_TMP=gone,
                                       says=f"bxwork: /tmp is not redirected, BX_TMP={gone} is not usable\n"), "1")

    def test_a_failed_realpath_shows_no_real_path(self):
        # the system leaves the path that failed in the caller's buffer
        self.assertEqual(self.run_py(
            "import ctypes; c = ctypes.CDLL(None); c.realpath.restype = ctypes.c_void_p; b = ctypes.create_string_buffer(1024);"
            "print(c.realpath(b'/work/no/such', b), b.value.decode())"), "None /work/no")

    def test_pipes_and_pathconf(self):
        self.assertEqual(self.run_py(
            "import os, stat; os.mkfifo('/work/p'); print(stat.S_ISFIFO(os.stat('/work/p').st_mode), os.pathconf('/work', 'PC_NAME_MAX'));"
            "os.mknod('/work/q', 0o600 | stat.S_IFIFO); print(stat.S_ISFIFO(os.stat('/work/q').st_mode))"), "True 255\nTrue")

    def test_a_path_too_long_is_not_cut(self):
        # cut to the limit it would name another file
        self.assertEqual(self.run_py(
            "import os\n"
            "p = '/work' + '/a' * 505\n"
            "try: os.stat(p)\n"
            "except OSError as e: print(type(e).__name__)"), "FileNotFoundError")

    def test_copy_rename_list(self):
        self.assertEqual(self.run_py(
            "import os, shutil; os.makedirs('/work/d/e'); open('/work/x','w').write('1');"
            "shutil.copy('/work/x','/work/y'); os.rename('/work/y','/work/z'); print(sorted(os.listdir('/work')))"),
            "['d', 'x', 'z']")
        # copy2 also copies the times, the mode and the flags
        self.assertEqual(self.run_py(
            "import os, shutil; shutil.copy2('/work/x','/work/x2'); shutil.copytree('/work/d','/work/d2');"
            "shutil.rmtree('/work/d'); os.remove('/work/x'); print(sorted(os.listdir('/work')))"),
            "['d2', 'x2', 'z']")

    def test_c_library_calls(self):
        # what Blender's own libraries use, past Python
        self.assertEqual(self.run_py(
            "import ctypes, os; c = ctypes.CDLL(None); t = ctypes.create_string_buffer(b'/work/t-XXXXXX');"
            "f = c.mkstemp(t); p = t.value.decode(); print(f > 0, p.startswith('/work/t-'), 'X' not in p[-6:], os.path.isfile(p));"
            "print(c.remove(t.value), os.path.exists(p))"), "True True True True\n0 False")

    def test_programs_and_libraries_in_work_load(self):
        (self.tmp / "one.c").write_text("int one(void) { return 1; }\nint main(void) { return 7; }\n")
        clang("-dynamiclib", "-o", self.work / "one.dylib", self.tmp / "one.c")
        clang("-o", self.work / "seven", self.tmp / "one.c")
        self.assertEqual(self.run_py("import ctypes; print(ctypes.CDLL('/work/one.dylib').one())"), "1")
        self.assertEqual(self.run_py("import subprocess; print(subprocess.run(['/work/seven'], cwd='/work').returncode)"), "7")

    def test_children_see_the_same_work(self):
        self.assertEqual(self.run_py(
            "import subprocess, sys; open('/work/x','w').write('1');"
            "print(subprocess.run([sys.executable, '-c', 'print(open(\"/work/x\").read())'], capture_output=True, text=True).stdout.strip())"), "1")

    def test_scenes_do_not_share_work(self):
        self.run_py("open('/work/x','w').write('1')")
        self.assertEqual(self.run_with(BX_WORK=self.tmp / "b/work", code="import os; print(os.path.exists('/work/x'))"), "False")

    def test_no_volumes_are_listed(self):
        src = self.build / "volumes.m"
        src.write_text(VOLUMES)
        exe = self.build / "volumes"
        clang("-framework", "Foundation", "-o", exe, src)
        count = lambda env: int(subprocess.run([exe], env={**os.environ, **env}, capture_output=True, text=True, check=True).stdout)
        self.assertGreater(count({}), 0)
        self.assertEqual(count({"DYLD_INSERT_LIBRARIES": str(self.lib), "BX_WORK": str(self.work)}), 0)


if __name__ == "__main__":
    unittest.main()
