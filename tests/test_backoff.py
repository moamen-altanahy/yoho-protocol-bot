import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.bot import backoff_delay  # noqa: E402
from yoho.config import ReconnectConfig  # noqa: E402


class BackoffTests(unittest.TestCase):
    def setUp(self):
        self.cfg = ReconnectConfig(base_delay=1.0, max_delay=60.0, factor=2.0, jitter=0.3)

    def test_it_grows_by_the_factor_and_stays_under_the_ceiling(self):
        for attempt in range(0, 12):
            for _ in range(50):
                delay = backoff_delay(attempt, self.cfg)
                expected = min(self.cfg.base_delay * (self.cfg.factor ** attempt), self.cfg.max_delay)
                self.assertGreaterEqual(delay, max(0.1, expected * (1 - self.cfg.jitter)))
                self.assertLessEqual(delay, expected * (1 + self.cfg.jitter))
                self.assertLessEqual(delay, self.cfg.max_delay * (1 + self.cfg.jitter))

    def test_it_never_returns_a_negative_or_zero_wait(self):
        tight = ReconnectConfig(base_delay=0.01, max_delay=0.01, factor=1.0, jitter=1.0)
        for _ in range(100):
            self.assertGreater(backoff_delay(3, tight), 0.0)

    def test_the_ceiling_holds_however_many_attempts_have_failed(self):
        for _ in range(50):
            self.assertLessEqual(backoff_delay(30, self.cfg), self.cfg.max_delay * (1 + self.cfg.jitter))

    def test_a_single_attempt_already_waits_at_least_the_base(self):
        self.assertGreaterEqual(backoff_delay(0, self.cfg), self.cfg.base_delay * (1 - self.cfg.jitter))


if __name__ == "__main__":
    unittest.main()
