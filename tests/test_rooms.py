import asyncio
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.adapter import Adapter  # noqa: E402
from yoho.config import Config  # noqa: E402
from yoho.errors import JoinDenied  # noqa: E402
from yoho.rooms import Room, RoomFilter, RoomRunner, RoomScanner  # noqa: E402
from yoho.state import State  # noqa: E402


class FakeAdapter(Adapter):
    name = "fake"

    def __init__(self, pages=None, denied=()):
        self.pages = pages or {}
        self.denied = set(denied)
        self.joined = []
        self.left = []
        self.listed = []

    async def list_rooms(self, page, page_size):
        self.listed.append((page, page_size))
        return list(self.pages.get(page, []))

    async def join_room(self, room_id):
        if room_id in self.denied:
            raise JoinDenied(1001, "room is full")
        self.joined.append(room_id)
        return {"code": 0, "roomId": room_id}

    async def leave_room(self, room_id):
        self.left.append(room_id)


def room(room_id, users=100, name=None, locked=False, language="", tags=None):
    return {"roomId": room_id, "name": name or f"room {room_id}", "users": users,
            "locked": locked, "language": language, "tags": tags or []}


class RoomParseTests(unittest.TestCase):
    def test_reads_the_shipped_field_names(self):
        parsed = Room.parse(room("R1", users=42, name="Aswan Chat", locked=True, language="ar", tags=["music"]))
        self.assertEqual(parsed.room_id, "R1")
        self.assertEqual(parsed.users, 42)
        self.assertEqual(parsed.name, "Aswan Chat")
        self.assertTrue(parsed.locked)
        self.assertEqual(parsed.language, "ar")
        self.assertEqual(parsed.tags, ["music"])

    def test_accepts_other_spellings_of_the_same_fields(self):
        parsed = Room.parse({"id": "R2", "title": "Tanta Night", "userCount": "77",
                             "isLocked": True, "labels": "chill, game"})
        self.assertEqual(parsed.room_id, "R2")
        self.assertEqual(parsed.name, "Tanta Night")
        self.assertEqual(parsed.users, 77)
        self.assertTrue(parsed.locked)
        self.assertEqual(parsed.tags, ["chill", "game"])

    def test_a_room_without_an_id_is_dropped(self):
        self.assertIsNone(Room.parse({"name": "nameless"}))

    def test_a_people_count_that_is_not_a_number_becomes_zero(self):
        self.assertEqual(Room.parse({"roomId": "R3", "users": "many"}).users, 0)


class RoomFilterTests(unittest.TestCase):
    def setUp(self):
        cfg = Config().scan
        cfg.min_users = 10
        cfg.max_users = 500
        cfg.skip_locked = True
        self.filter = RoomFilter(cfg)

    def test_people_range_is_enforced_at_both_ends(self):
        self.assertFalse(self.filter.accept(Room.parse(room("R1", users=9))))
        self.assertTrue(self.filter.accept(Room.parse(room("R2", users=10))))
        self.assertTrue(self.filter.accept(Room.parse(room("R3", users=500))))
        self.assertFalse(self.filter.accept(Room.parse(room("R4", users=501))))

    def test_locked_rooms_are_skipped_only_when_asked(self):
        self.assertFalse(self.filter.accept(Room.parse(room("R1", locked=True))))
        self.filter.cfg.skip_locked = False
        self.assertTrue(self.filter.accept(Room.parse(room("R1", locked=True))))

    def test_language_filter_ignores_a_room_that_does_not_declare_one(self):
        self.filter.cfg.language = "ar"
        self.assertTrue(self.filter.accept(Room.parse(room("R1", language="ar"))))
        self.assertTrue(self.filter.accept(Room.parse(room("R2", language=""))))
        self.assertFalse(self.filter.accept(Room.parse(room("R3", language="en"))))

    def test_required_and_refused_words_read_name_and_tags(self):
        self.filter.cfg.keywords = ["music"]
        self.assertTrue(self.filter.accept(Room.parse(room("R1", name="Cairo Music"))))
        self.assertTrue(self.filter.accept(Room.parse(room("R2", name="Cairo", tags=["music"]))))
        self.assertFalse(self.filter.accept(Room.parse(room("R3", name="Cairo Chat"))))

        self.filter.cfg.keywords = []
        self.filter.cfg.exclude_keywords = ["family"]
        self.assertFalse(self.filter.accept(Room.parse(room("R4", name="Family Lounge"))))
        self.assertTrue(self.filter.accept(Room.parse(room("R5", name="Cairo Chat"))))

    def test_the_score_puts_a_word_match_first(self):
        self.filter.cfg.keywords = ["music"]
        music = Room.parse(room("R1", users=20, name="Cairo Music"))
        busy = Room.parse(room("R2", users=400, name="Cairo Chat"))
        self.assertGreater(self.filter.score(music), self.filter.score(busy))


class ScannerTests(unittest.TestCase):
    def test_pages_are_pulled_and_duplicates_dropped(self):
        cfg = Config()
        cfg.scan.page_size = 2
        cfg.scan.pages = 3
        cfg.scan.min_users = 0
        adapter = FakeAdapter({1: [room("R1"), room("R2")], 2: [room("R2"), room("R3")], 3: []})
        rooms = asyncio.run(RoomScanner(adapter, cfg).scan())
        self.assertEqual(sorted(r.room_id for r in rooms), ["R1", "R2", "R3"])
        self.assertEqual(adapter.listed, [(1, 2), (2, 2), (3, 2)], "a full page asks for the next one, an empty page ends the scan")

    def test_only_the_best_candidates_are_kept(self):
        cfg = Config()
        cfg.scan.min_users = 0
        cfg.scan.max_candidates = 2
        adapter = FakeAdapter({1: [room("R1", users=1), room("R2", users=900), room("R3", users=50)]})
        rooms = asyncio.run(RoomScanner(adapter, cfg).scan())
        self.assertEqual([r.room_id for r in rooms], ["R2", "R3"])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config()
        self.cfg.scan.min_users = 0
        self.cfg.scan.max_candidates = 5
        self.cfg.join.dwell_seconds = 0
        self.cfg.join.room_cooldown_seconds = 600
        self.state = State(pathlib.Path(self.tmp.name) / "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_refused_room_goes_on_cooldown_and_the_next_one_is_joined(self):
        adapter = FakeAdapter({1: [room("R1", users=900), room("R2", users=800)]}, denied={"R1"})
        asyncio.run(RoomRunner(adapter, self.cfg, self.state).cycle())
        self.assertEqual(adapter.joined, ["R2"])
        self.assertEqual(adapter.left, ["R2"])
        self.assertTrue(self.state.on_cooldown("R1", 600), "the refused room is left alone for a while")
        self.assertTrue(self.state.on_cooldown("R2", 600), "a room that was left is rotated out too")

    def test_a_room_on_cooldown_is_not_tried_again(self):
        self.state.set_cooldown("R1", 600)
        adapter = FakeAdapter({1: [room("R1", users=900), room("R2", users=800)]})
        asyncio.run(RoomRunner(adapter, self.cfg, self.state).cycle())
        self.assertEqual(adapter.joined, ["R2"])

    def test_a_cycle_with_nothing_joinable_joins_nothing(self):
        adapter = FakeAdapter({1: [room("R1", users=900)]}, denied={"R1"})
        asyncio.run(RoomRunner(adapter, self.cfg, self.state).cycle())
        self.assertEqual(adapter.joined, [])
        self.assertEqual(adapter.left, [])


if __name__ == "__main__":
    unittest.main()
