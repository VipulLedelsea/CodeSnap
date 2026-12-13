"""One cap on live calls in flight, whatever the file, window and check worker counts add up to."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from core import usage


class Slow:
    """A client whose calls take a moment and which records how many ran at once."""
    def __init__(self, fail_with=None):
        self.lock, self.now, self.most, self.fail_with = threading.Lock(), 0, 0, fail_with
        self.messages = self

    def create(self, **kw):
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.02)
        with self.lock:
            self.now -= 1
        if self.fail_with:
            raise self.fail_with
        return SimpleNamespace(usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn", model="m", content=[])


def test_calls_in_flight_never_exceed_the_cap(monkeypatch):
    monkeypatch.setenv("CODESNAP_MAX_INFLIGHT", "5")
    usage.FLIGHT.reset()
    client = Slow()
    wrapped = usage.UsageTracker().wrap(client)
    with ThreadPoolExecutor(40) as pool:
        list(pool.map(lambda i: wrapped.messages.create(model="m", max_tokens=1, messages=[]), range(60)))
    assert client.most <= 5
    stats = usage.flight_stats()
    assert stats["peak_in_flight"] <= 5 and stats["calls"] == 60 and stats["cap"] == 5
    assert usage.FLIGHT.active == 0


def test_a_failed_call_gives_its_slot_back_and_a_refusal_is_counted(monkeypatch):
    monkeypatch.setenv("CODESNAP_MAX_INFLIGHT", "2")
    usage.FLIGHT.reset()
    refused = type("RateLimitError", (Exception,), {})("429")
    wrapped = usage.UsageTracker().wrap(Slow(fail_with=refused))
    for _ in range(6):
        try:
            wrapped.messages.create(model="m", max_tokens=1, messages=[])
        except Exception:
            pass
    assert usage.FLIGHT.active == 0 and usage.flight_stats()["rate_limited"] == 6


def test_the_default_cap_leaves_room_under_the_account_limits(monkeypatch):
    monkeypatch.delenv("CODESNAP_MAX_INFLIGHT", raising=False)
    assert usage.max_inflight() == 64


def test_the_budget_check_does_not_open_the_database_for_every_call(monkeypatch):
    opened = []
    from core.model import ProgramStore
    real = ProgramStore.open

    def counting(*a, **k):
        opened.append(1)
        return real(*a, **k)
    monkeypatch.setattr(ProgramStore, "open", staticmethod(counting))
    budget = usage.SavedBudget("nonexistent-program")
    budget._passed_at = time.monotonic()
    for _ in range(20):
        budget.check(None)
    assert not opened

