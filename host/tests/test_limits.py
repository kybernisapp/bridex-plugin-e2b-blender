"""The limits of the Blender host.

  python3 -m unittest host.tests.test_limits -v
"""
import unittest

from host.limits import Limits, busy_jobs, disk_is_low, evictions, refuse_reason

L = Limits()


class RefuseReason(unittest.TestCase):
    def test_room_at_the_very_limits(self):
        self.assertIsNone(refuse_reason(5, 2, 20, 50, L))

    def test_all_scenes_open(self):
        self.assertEqual(refuse_reason(6, 0, 80, 500, L), "all 6 scenes are open")

    def test_too_many_jobs(self):
        self.assertEqual(refuse_reason(1, 3, 80, 500, L), "3 jobs are running")

    def test_numbers_in_the_reasons_are_real(self):
        self.assertEqual(refuse_reason(2, 0, 80, 500, Limits(max_scenes=2)), "all 2 scenes are open")
        self.assertEqual(refuse_reason(1, 4, 80, 500, L), "4 jobs are running")

    def test_low_memory(self):
        self.assertEqual(refuse_reason(1, 0, 19, 500, L), "low memory")

    def test_low_disk_space(self):
        self.assertEqual(refuse_reason(1, 0, 80, 49, L), "low disk space")


class DiskIsLow(unittest.TestCase):
    def test_below_the_limit(self):
        self.assertFalse(disk_is_low(25, set(), L))
        self.assertTrue(disk_is_low(24.9, set(), L))

    def test_waits_for_the_scene_that_is_closing(self):
        self.assertFalse(disk_is_low(1, {"a"}, L))


class BusyJobs(unittest.TestCase):
    def test_counts_background_jobs_and_long_live_calls(self):
        jobs = [{"kind": "background", "status": "running", "elapsed_s": 1},
                {"kind": "live", "status": "running", "elapsed_s": 29},
                {"kind": "live", "status": "running", "elapsed_s": 31},
                {"kind": "background", "status": "done", "elapsed_s": 90}]
        self.assertEqual(busy_jobs(jobs, L), 2)

    def test_a_call_is_long_only_past_the_limit(self):
        self.assertEqual(busy_jobs([{"kind": "live", "status": "running", "elapsed_s": 30}], L), 0)


class Evictions(unittest.TestCase):
    def test_enough_memory(self):
        self.assertEqual(evictions({"a": 2, "b": 5}, set(), 15, L), [])

    def test_the_largest_goes(self):
        self.assertEqual(evictions({"a": 2, "b": 5}, set(), 9, L), [("b", False)])

    def test_waits_for_the_scene_that_is_closing(self):
        self.assertEqual(evictions({"a": 2, "b": 5}, {"b"}, 9, L), [])

    def test_no_waiting_when_memory_is_almost_gone(self):
        self.assertEqual(evictions({"a": 2, "b": 5}, {"b"}, 4, L), [("b", True)])

    def test_a_scene_over_the_cap_always_goes(self):
        self.assertEqual(evictions({"a": 2, "b": 16.1}, set(), 80, L), [("b", False)])
        self.assertEqual(evictions({"a": 2, "b": 16.1}, {"a"}, 80, L), [("b", False)])
        self.assertEqual(evictions({"a": 17, "b": 18}, set(), 80, L), [("a", False), ("b", False)])

    def test_a_scene_at_the_cap_stays(self):
        self.assertEqual(evictions({"a": 2, "b": 16}, set(), 80, L), [])

    def test_a_scene_over_the_cap_is_not_asked_twice(self):
        self.assertEqual(evictions({"a": 2, "b": 16.1}, {"b"}, 80, L), [])
        self.assertEqual(evictions({"a": 2, "b": 16.1}, {"b"}, 4, L), [("b", True)])

    def test_a_scene_over_the_cap_is_enough_for_low_memory(self):
        self.assertEqual(evictions({"a": 2, "b": 16.1}, set(), 9, L), [("b", False)])

    def test_goes_on_until_memory_is_back(self):
        self.assertEqual(evictions({"a": 2, "b": 5}, set(), 9, L), [("b", False)])
        self.assertEqual(evictions({"a": 2}, set(), 15, L, recovering=True), [("a", False)])
        self.assertEqual(evictions({"a": 2}, set(), 20, L, recovering=True), [])

    def test_nothing_to_close(self):
        self.assertEqual(evictions({}, set(), 2, L), [])


if __name__ == "__main__":
    unittest.main()
