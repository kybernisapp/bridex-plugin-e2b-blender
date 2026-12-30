"""bx_gpu.py: Cycles renders on Metal whatever a script asks for.

    BX_TEST_BLENDER=<Blender of the bundle> python3 -m unittest host.tests.test_bx_gpu -v

scene.cycles.device can say GPU while the CPU does the work, so the proof is time:
a render on the CPU keeps many cores busy, one on the GPU keeps none. The first run
of a new Blender may take minutes: macOS compiles the Metal kernels and keeps them.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[1]
BLENDER = os.environ.get("BX_TEST_BLENDER")
WARNING = "BX: this render runs on the CPU"

# render() prints "RENDER <CPU seconds> <wall seconds>"
COMMON = """
import os, time
import bpy

def build():
    s = bpy.context.scene
    s.render.engine = "CYCLES"
    s.cycles.device = "CPU"
    s.cycles.samples = 256
    s.cycles.use_adaptive_sampling = s.cycles.use_denoising = False
    s.render.resolution_x = s.render.resolution_y = 512
    s.render.resolution_percentage = 100
    bpy.ops.mesh.primitive_monkey_add(size=4)
    bpy.context.object.modifiers.new("s", "SUBSURF").render_levels = 3
    bpy.ops.object.light_add(type="SUN", location=(0, 0, 5))
    bpy.ops.object.camera_add(location=(0, -8, 0), rotation=(1.5708, 0, 0))
    s.camera = bpy.context.object

def render():
    c, t = time.process_time(), time.time()
    bpy.ops.render.render()
    print("RENDER", time.process_time() - c, time.time() - t, flush=True)

prefs = lambda: bpy.context.preferences.addons["cycles"].preferences
"""


@unittest.skipUnless(BLENDER, "BX_TEST_BLENDER is not set")
class BxGpu(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        (cls.tmp / "startup").mkdir()
        shutil.copy(HOST / "bx_gpu.py", cls.tmp / "startup")
        if "METAL 0" in cls.blender("import _cycles; print('METAL', len([d for d in _cycles.available_devices('METAL') if d[1] == 'METAL']))"):
            raise unittest.SkipTest("no Metal device")

    @classmethod
    def blender(cls, code, state=""):
        script = cls.tmp / "script.py"
        script.write_text(COMMON + code)
        env = {**os.environ, "BLENDER_SYSTEM_SCRIPTS": str(cls.tmp), "BLENDER_USER_RESOURCES": str(cls.tmp / "user"), "BX_STATE": str(state)}
        r = subprocess.run([BLENDER, "-b", "--factory-startup", "--python-exit-code", "1", "--python", script],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
        if r.returncode:
            raise AssertionError(r.stdout)
        return r.stdout

    def renders(self, code):
        """Runs code; what did each render use, how many warnings, how many lines counted."""
        with tempfile.TemporaryDirectory() as state:
            out = self.blender(code, state)
            counter = Path(state) / "cpu_renders"
            counted = len(counter.read_text().splitlines()) if counter.exists() else 0
        times = [tuple(map(float, l.split()[1:])) for l in out.splitlines() if l.startswith("RENDER ")]
        return ["CPU" if cpu > 2 * wall else "GPU" for cpu, wall in times], out.count(WARNING), counted

    def test_a_script_asks_for_the_cpu(self):
        self.assertEqual(self.renders("build(); render()"), (["GPU"], 0, 0))

    def test_a_script_switches_metal_off(self):
        self.assertEqual(self.renders("build(); prefs().compute_device_type = 'NONE'; render(); render()"), (["GPU", "GPU"], 0, 0))
        # Metal chosen, but only the CPU ticked in the list of devices
        self.assertEqual(self.renders(
            "build(); prefs().refresh_devices()\n"
            "for d in prefs().devices: d.use = d.type == 'CPU'\n"
            "render()"), (["GPU"], 0, 0))

    def test_a_script_resets_the_settings(self):
        self.assertEqual(self.renders("bpy.ops.wm.read_factory_settings(use_empty=True); build(); render()"), (["GPU"], 0, 0))

    def test_a_render_without_metal_is_reported(self):
        self.assertEqual(self.renders(
            "import bx_gpu; bx_gpu.metal = lambda: False\n"
            "build(); prefs().compute_device_type = 'NONE'; render(); render()"), (["CPU", "CPU"], 2, 2))

    def test_a_render_that_cannot_be_counted_goes_on(self):
        out = self.blender("import bx_gpu; bx_gpu.metal = lambda: False\nbuild(); render(); print('AFTER')", "/no/such/folder")
        self.assertIn("RENDER ", out)
        self.assertIn("AFTER", out)
        self.assertIn("it was not counted", out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main()
