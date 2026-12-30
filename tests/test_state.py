import json
import pathlib
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.state import State  # noqa: E402


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_room_stays_on_cooldown_until_its_time_is_up(self):
        state = State(self.path)
        self.assertFalse(state.on_cooldown("R1", 600))
        state.set_cooldown("R1", 600)
        self.assertTrue(state.on_cooldown("R1", 600))

    def test_an_expired_cooldown_is_dropped_on_load(self):
        state = State(self.path)
        state.set_cooldown("R1", 600)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        raw["cooldowns"]["R1"] = time.time() - 1
        self.path.write_text(json.dumps(raw), encoding="utf-8")

        reloaded = State(self.path)

        self.assertFalse(reloaded.on_cooldown("R1", 600))
        self.assertNotIn("R1", reloaded.data["cooldowns"])

    def test_the_cooldown_survives_a_restart(self):
        State(self.path).set_cooldown("R1", 600)
        self.assertTrue(State(self.path).on_cooldown("R1", 600))

    def test_the_join_history_keeps_the_last_fifty_and_the_last_room(self):
        state = State(self.path)
        for i in range(60):
            state.mark_joined(f"R{i}", f"room {i}")
        self.assertEqual(len(state.data["joined"]), 50)
        self.assertEqual(state.data["joined"][0]["room_id"], "R59")
        self.assertEqual(state.data["last_room"]["room_id"], "R59")
        self.assertEqual(State(self.path).data["last_room"]["room_id"], "R59")

    def test_a_corrupt_state_file_does_not_stop_the_bot(self):
        self.path.write_text("{not json", encoding="utf-8")
        state = State(self.path)
        self.assertEqual(state.data["cooldowns"], {})
        self.assertFalse(state.on_cooldown("R1", 600))

    def test_writing_is_atomic_and_leaves_no_temporary_file(self):
        state = State(self.path)
        state.set_cooldown("R1", 60)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["state.json"])


if __name__ == "__main__":
    unittest.main()
