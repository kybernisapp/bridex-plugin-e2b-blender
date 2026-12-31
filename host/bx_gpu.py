"""Cycles renders on the Mac's GPU, whatever device a script asks for.

Agents' scripts are written for a cloud sandbox without a GPU and ask for the CPU.
Two things put a render on the GPU: Metal enabled in the Cycles preferences and the
scene's own device. Metal comes on when Blender starts and again after everything
that resets the preferences, such as read_factory_settings. When a render starts,
the scene's device is switched, and Metal is turned on again if a script turned it
off: Blender 5.3.1 still takes that into account for the same render, 5.2 did not.
Only a render that cannot have Metal is left on the CPU, with a warning. Bakes are not
switched: they stay on the device the script asks for.

Blender loads this file from a "startup" folder. With --factory-startup it skips
the user's folder, so point BLENDER_SYSTEM_SCRIPTS at the folder that holds
"startup". A background job also calls metal() from its command line:

    BRIDEX_BLENDER_ARGS=["--python-expr","import bx_gpu; bx_gpu.metal()"]

Env: BX_STATE (a folder; a line in its cpu_renders for every render on the CPU).
"""
import os
import time

import bpy
from bpy.app.handlers import persistent


def _cycles():
    addon = bpy.context.preferences.addons.get("cycles")
    return addon.preferences if addon else None


def _metal_on():
    p = _cycles()
    return bool(p) and p.compute_device_type == "METAL" and any(d.use and d.type == "METAL" for d in p.devices)


def metal() -> bool:
    """Turn Metal on for Cycles; False when this Blender has no Metal device."""
    p = _cycles()
    if p and not _metal_on():
        try:
            p.compute_device_type = "METAL"
        except TypeError:  # not in the list of a Blender built without Metal
            return False
        p.refresh_devices()
        for d in p.devices:
            d.use = d.type == "METAL"
    return _metal_on()


@persistent
def _loaded(*_):
    metal()


@persistent
def _render_starts(scene, *_):
    if scene.render.engine != "CYCLES":
        return
    if metal():
        scene.cycles.device = "GPU"
        return
    print("BX: this render runs on the CPU", flush=True)
    state = os.environ.get("BX_STATE")
    if state:
        try:
            with open(os.path.join(state, "cpu_renders"), "a") as f:
                f.write(f"{int(time.time())} {os.getpid()}\n")
        except OSError as e:  # a full disk must not stop the render
            print(f"BX: it was not counted: {e}", flush=True)


def _handlers():
    h = bpy.app.handlers
    return ((h.load_post, _loaded), (h.load_factory_preferences_post, _loaded),
            (h.load_factory_startup_post, _loaded), (h.render_init, _render_starts))


def register():
    for event, handler in _handlers():
        event.append(handler)


def unregister():
    for event, handler in _handlers():
        if handler in event:  # a script may have cleared the list
            event.remove(handler)
