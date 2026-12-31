import asyncio
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.boxes import Box, BoxFilter, BoxRunner, BoxScanner, extract_rewards  # noqa: E402
from yoho.config import Config  # noqa: E402
from yoho.errors import BoxDenied, ConnectionClosed, RequestTimeout  # noqa: E402
from yoho.state import State  # noqa: E402


def make_cfg():
    cfg = Config()
    cfg.boxes.interval_seconds = 0.01
    cfg.boxes.retry_delay_seconds = 0
    cfg.boxes.cooldown_seconds = 600
    return cfg


class FakeAdapter:
    """Stands in for the socket: answers the two calls the box loop makes."""

    name = "fake"

    def __init__(self, boxes, replies=None, raises=None):
        self.pages = boxes            # list of pages, each a list of raw box dicts
        self.replies = replies or {}  # box id -> body returned by open_box
        self.raises = raises or {}    # box id -> exception to raise on open
        self.opened = []
        self.list_calls = []

    async def list_boxes(self, page, page_size):
        self.list_calls.append((page, page_size))
        index = page - 1
        return self.pages[index] if index < len(self.pages) else []

    async def open_box(self, box_id, count=1, box_type=""):
        self.opened.append((box_id, count, box_type))
        problem = self.raises.get(box_id)
        if isinstance(problem, list):
            problem = problem.pop(0) if problem else None
        if problem is not None:
            raise problem
        return self.replies.get(box_id, {"code": 0, "rewards": [{"rewardName": "Rose", "rewardCount": 2}]})


def run(coro):
    return asyncio.run(coro)


class BoxParseTests(unittest.TestCase):
    def test_it_reads_the_wire_names(self):
        box = Box.parse({"boxId": "B1", "boxType": "gold", "boxName": "Golden", "count": 3, "cost": 50})
        self.assertEqual((box.box_id, box.box_type, box.name, box.count, box.cost), ("B1", "gold", "Golden", 3, 50))

    def test_it_reads_the_other_names_too(self):
        box = Box.parse({"id": 7, "type": "event", "title": "Event", "left": "4", "price": "10"})
        self.assertEqual((box.box_id, box.name, box.count, box.cost), ("7", "Event", 4, 10))

    def test_a_box_without_an_id_is_skipped(self):
        self.assertIsNone(Box.parse({"name": "nameless"}))

    def test_a_missing_count_defaults_to_one_and_a_bad_one_to_one(self):
        self.assertEqual(Box.parse({"boxId": "B"}).count, 1)
        self.assertEqual(Box.parse({"boxId": "B", "count": "many"}).count, 1)

    def test_the_label_falls_back_from_name_to_type_to_id(self):
        self.assertEqual(Box.parse({"boxId": "B", "boxName": "N"}).label, "N")
        self.assertEqual(Box.parse({"boxId": "B", "boxType": "T"}).label, "T")
        self.assertEqual(Box.parse({"boxId": "B"}).label, "B")


class RewardTests(unittest.TestCase):
    def test_rewards_under_the_mapped_key(self):
        got = extract_rewards({"rewards": [{"rewardName": "Crown", "rewardCount": 3}]})
        self.assertEqual([(r["name"], r["count"]) for r in got], [("Crown", 3)])

    def test_other_keys_for_the_same_list(self):
        for key in ("items", "drops", "awards", "prize", "results"):
            with self.subTest(key=key):
                got = extract_rewards({key: [{"name": "Star", "count": 1}]})
                self.assertEqual(got[0]["name"], "Star")

    def test_a_single_reward_object_is_one_reward(self):
        got = extract_rewards({"reward": {"rewardId": "rw1", "rewardCount": 2}})
        self.assertEqual(got, [{"name": "rw1", "count": 2, "raw": {"rewardId": "rw1", "rewardCount": 2}}])

    def test_a_nested_body_is_followed(self):
        got = extract_rewards({"data": {"rewards": [{"name": "Gift", "count": 1}]}})
        self.assertEqual(got[0]["name"], "Gift")

    def test_a_plain_string_reward_still_counts(self):
        got = extract_rewards({"rewards": ["Diamond"]})
        self.assertEqual(got, [{"name": "Diamond", "count": 1}])

    def test_no_reward_key_means_no_rewards(self):
        self.assertEqual(extract_rewards({"code": 0, "balance": 10}), [])


class BoxFilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.filter = BoxFilter(self.cfg.boxes)

    def test_a_box_below_the_minimum_count_is_refused(self):
        self.cfg.boxes.min_count = 2
        self.assertFalse(self.filter.accept(Box.parse({"boxId": "B", "count": 1})))
        self.assertTrue(self.filter.accept(Box.parse({"boxId": "B", "count": 2})))

    def test_only_types_keeps_what_matches(self):
        self.cfg.boxes.only_types = ["gold"]
        self.assertTrue(self.filter.accept(Box.parse({"boxId": "B", "boxType": "gold"})))
        self.assertFalse(self.filter.accept(Box.parse({"boxId": "B", "boxType": "normal"})))

    def test_skip_types_drops_what_matches(self):
        self.cfg.boxes.skip_types = ["event"]
        self.assertFalse(self.filter.accept(Box.parse({"boxId": "B", "boxType": "event"})))
        self.assertTrue(self.filter.accept(Box.parse({"boxId": "B", "boxType": "gold"})))


class ScannerTests(unittest.TestCase):
    def test_it_pages_until_a_short_page_and_drops_duplicates(self):
        cfg = make_cfg()
        cfg.boxes.pages = 3
        cfg.boxes.page_size = 2
        adapter = FakeAdapter([
            [{"boxId": "B1"}, {"boxId": "B2"}],
            [{"boxId": "B2"}, {"boxId": "B3"}],
            [{"boxId": "B4"}],
        ])
        boxes = run(BoxScanner(adapter, cfg).scan())
        self.assertEqual([b.box_id for b in boxes], ["B1", "B2", "B3", "B4"])
        self.assertEqual(adapter.list_calls, [(1, 2), (2, 2), (3, 2)])

    def test_it_stops_on_an_empty_page(self):
        cfg = make_cfg()
        cfg.boxes.pages = 5
        cfg.boxes.page_size = 1
        adapter = FakeAdapter([[{"boxId": "B1"}], []])
        boxes = run(BoxScanner(adapter, cfg).scan())
        self.assertEqual([b.box_id for b in boxes], ["B1"])
        self.assertEqual(len(adapter.list_calls), 2)


class RunnerTests(unittest.TestCase):
    def test_a_cycle_opens_boxes_and_records_the_rewards(self):
        cfg = make_cfg()
        adapter = FakeAdapter([[{"boxId": "B1", "boxName": "Standard", "count": 5}]])
        with tempfile.TemporaryDirectory() as tmp:
            state = State(pathlib.Path(tmp) / "state.json")
            results = run(BoxRunner(adapter, cfg, state).cycle())
            self.assertEqual(len(results), 1)
            self.assertEqual(adapter.opened, [("B1", 1, "")])
            self.assertEqual(state.data["boxes"]["opened"], 1)
            self.assertEqual(state.data["boxes"]["rewards"], {"Rose": 2})
            saved = State(pathlib.Path(tmp) / "state.json")
            self.assertEqual(saved.data["boxes"]["opened"], 1)

    def test_max_per_cycle_caps_the_opens(self):
        cfg = make_cfg()
        cfg.boxes.max_per_cycle = 1
        adapter = FakeAdapter([[{"boxId": "B1"}, {"boxId": "B2"}]])
        with tempfile.TemporaryDirectory() as tmp:
            results = run(BoxRunner(adapter, cfg, State(pathlib.Path(tmp) / "s.json")).cycle())
        self.assertEqual([r.box.box_id for r in results], ["B1"])
        self.assertEqual(adapter.opened, [("B1", 1, "")])

    def test_open_count_is_asked_for(self):
        cfg = make_cfg()
        cfg.boxes.open_count = 3
        adapter = FakeAdapter([[{"boxId": "B1", "boxType": "gold"}]])
        with tempfile.TemporaryDirectory() as tmp:
            run(BoxRunner(adapter, cfg, State(pathlib.Path(tmp) / "s.json")).cycle())
        self.assertEqual(adapter.opened, [("B1", 3, "gold")])

    def test_a_denied_box_is_cooled_down_and_not_retried_this_cycle(self):
        cfg = make_cfg()
        adapter = FakeAdapter([[{"boxId": "B1"}]], raises={"B1": BoxDenied(1002, "box is empty")})
        with tempfile.TemporaryDirectory() as tmp:
            state = State(pathlib.Path(tmp) / "s.json")
            self.assertEqual(run(BoxRunner(adapter, cfg, state).cycle()), [])
            self.assertEqual(len(adapter.opened), 1)
            self.assertTrue(state.on_cooldown("box:B1", cfg.boxes.cooldown_seconds))
            # the next cycle skips it while the cooldown holds
            self.assertEqual(run(BoxRunner(adapter, cfg, state).cycle()), [])
            self.assertEqual(len(adapter.opened), 1)

    def test_a_failed_attempt_is_retried_then_given_up(self):
        cfg = make_cfg()
        cfg.boxes.open_attempts = 2
        adapter = FakeAdapter([[{"boxId": "B1"}]], raises={"B1": [RequestTimeout("timed out"), None]})
        with tempfile.TemporaryDirectory() as tmp:
            results = run(BoxRunner(adapter, cfg, State(pathlib.Path(tmp) / "s.json")).cycle())
        self.assertEqual(len(results), 1)
        self.assertEqual(len(adapter.opened), 2)

    def test_attempts_that_all_fail_put_the_box_on_cooldown(self):
        cfg = make_cfg()
        cfg.boxes.open_attempts = 2
        adapter = FakeAdapter([[{"boxId": "B1"}]], raises={"B1": RequestTimeout("timed out")})
        with tempfile.TemporaryDirectory() as tmp:
            state = State(pathlib.Path(tmp) / "s.json")
            self.assertEqual(run(BoxRunner(adapter, cfg, state).cycle()), [])
            self.assertEqual(len(adapter.opened), 2)
            self.assertTrue(state.on_cooldown("box:B1", cfg.boxes.cooldown_seconds))

    def test_a_lost_connection_stops_the_cycle_instead_of_spinning(self):
        cfg = make_cfg()
        adapter = FakeAdapter([[{"boxId": "B1"}]], raises={"B1": ConnectionClosed("peer closed")})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConnectionClosed):
                run(BoxRunner(adapter, cfg, State(pathlib.Path(tmp) / "s.json")).cycle())

    def test_no_boxes_means_no_calls_and_no_results(self):
        cfg = make_cfg()
        adapter = FakeAdapter([[]])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(run(BoxRunner(adapter, cfg, State(pathlib.Path(tmp) / "s.json")).cycle()), [])
        self.assertEqual(adapter.opened, [])


class StateRecordTests(unittest.TestCase):
    def test_totals_add_up_across_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State(pathlib.Path(tmp) / "state.json")
            state.record_box_open("B1", "Standard", 1, [{"name": "Rose", "count": 2}])
            state.record_box_open("B2", "Golden", 2, [{"name": "Rose", "count": 1}, {"name": "Crown", "count": 1}])
            self.assertEqual(state.data["boxes"]["opened"], 2)
            self.assertEqual(state.data["boxes"]["rewards"], {"Rose": 3, "Crown": 1})
            self.assertEqual([h["box_id"] for h in state.data["boxes"]["history"]], ["B2", "B1"])

    def test_the_history_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State(pathlib.Path(tmp) / "state.json")
            for n in range(105):
                state.record_box_open(f"B{n}", "Standard", 1, [])
            self.assertEqual(len(state.data["boxes"]["history"]), 100)
            self.assertEqual(state.data["boxes"]["history"][0]["box_id"], "B104")


if __name__ == "__main__":
    unittest.main()
