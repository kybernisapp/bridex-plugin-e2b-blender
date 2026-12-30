"""Pure decisions of the Blender host: may a new scene open, which one has to go.

No input or output here. bxhost.py asks every few seconds. The other service on
the same Mac matters more than the scenes.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    max_scenes: int = 6
    max_jobs: int = 3
    long_call_s: int = 30  # a live call running longer than this counts as a job
    min_free_open_pct: int = 20
    min_disk_gb: int = 50
    evict_disk_gb: int = 25  # free disk space that starts eviction, the largest folder first
    scene_max_gb: float = 10
    evict_below_pct: int = 10  # free memory that starts eviction
    evict_until_pct: int = 20  # and the level it goes on to
    evict_now_pct: int = 5  # below this there is no time to save
    evict_grace_s: int = 120  # time to save a scene before it is closed


def busy_jobs(jobs: list[dict], limits: Limits) -> int:
    """Running background jobs and long live calls."""
    return sum(j["status"] == "running" and (j["kind"] == "background" or j["elapsed_s"] > limits.long_call_s)
               for j in jobs)


def refuse_reason(scenes: int, jobs: int, free_pct: float, disk_gb: float, limits: Limits) -> str | None:
    """Why a new scene may not open, or None."""
    if scenes >= limits.max_scenes:
        return f"all {limits.max_scenes} scenes are open"
    if jobs >= limits.max_jobs:
        return f"{jobs} jobs are running"
    if free_pct < limits.min_free_open_pct:
        return "low memory"
    if disk_gb < limits.min_disk_gb:
        return "low disk space"
    return None


def disk_is_low(free_gb: float, closing: set[str], limits: Limits) -> bool:
    """Must a scene go for its folder? One at a time, as for memory."""
    return free_gb < limits.evict_disk_gb and not closing


def evictions(sizes_gb: dict[str, float], closing: set[str], free_pct: float, limits: Limits,
              recovering: bool = False) -> list[tuple[str, bool]]:
    """Scenes to close now, as (id, at once).

    closing: scenes already asked to close. recovering: a scene was closed for low
    memory and free memory has not reached evict_until_pct yet.
    """
    now = free_pct < limits.evict_now_pct
    out = [(sid, now) for sid, gb in sizes_gb.items()
           if gb > limits.scene_max_gb and (now or sid not in closing)]
    low = free_pct < (limits.evict_until_pct if recovering else limits.evict_below_pct)
    # one at a time: see what a closing scene gives back before taking another
    if low and not out and sizes_gb and (now or not closing):
        out.append((max(sizes_gb, key=sizes_gb.get), now))
    return out
