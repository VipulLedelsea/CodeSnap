import os
import threading
from concurrent.futures import ThreadPoolExecutor
import time

PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-5-5": (0.1, 0.5),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-fable-5-1": (10.0, 50.0),
}


def price_for(model: str):
    model = model or ""
    for key in sorted(PRICES, key=len, reverse=True):
        if model.startswith(key):
            return PRICES[key]
    return None


def cost(model: str, input_tokens, output_tokens, *, cache_write_tokens=0, cache_read_tokens=0, cache_write_1h_tokens=0):
    price = price_for(model)
    if price is None or input_tokens is None or output_tokens is None:
        return None
    read_rate = 0.05 if model.startswith('claude-opus-5-5') else 0.025 if model.startswith('claude-fable-5-1') else 0.05 if model.startswith('claude-sonnet-5-6') else 0.1
    weighted = input_tokens + cache_write_tokens * 1.25 + cache_write_1h_tokens * 2 + cache_read_tokens * read_rate
    return round((weighted * price[0] + output_tokens * price[1]) / 1_000_000, 6)


def cached_request(kwargs):
    """Cache stable tools/system prefix, leaving changing screenshot content uncached."""
    import os
    import copy
    if os.environ.get('CODESNAP_PROMPT_CACHE', '1').lower() in ('0', 'false', 'off'):
        return kwargs
    if not str(kwargs.get('model', '')).startswith('claude-'):
        return kwargs
    def marked(value):
        if isinstance(value, dict):
            return 'cache_control' in value or any(marked(v) for v in value.values())
        return isinstance(value, list) and any(marked(v) for v in value)
    if marked(kwargs):
        return kwargs  # preserve caller breakpoints and TTLs, including the four-point limit
    system = kwargs.get('system')
    if isinstance(system, str) and system:
        system = [{'type': 'text', 'text': system}]
    elif isinstance(system, list) and system and system[-1].get('type') == 'text':
        system = copy.deepcopy(system)
    else:
        return kwargs
    system[-1]['cache_control'] = {'type': 'ephemeral'}
    return {**kwargs, 'system': system}


_STEPS = None


def _step_table():
    global _STEPS
    if _STEPS is None:
        table = []
        try:
            from core import analysis
            table += [(analysis.EXTRACT_JSON_SYSTEM_PROMPT, "transcribe"), (analysis.EXTRACT_SYSTEM_PROMPT, "transcribe"),
                      (analysis.EXTRACT_INDENT_SYSTEM_PROMPT, "transcribe"), (analysis.FINALIZE_SYSTEM_PROMPT, "classify"),
                      (analysis.FIX_SYSTEM_PROMPT, "fix"), (analysis.EXPLAIN_SYSTEM_PROMPT, "explain_error"),
                      (analysis.INDENT_REVIEW_SYSTEM, "indent_review"), (analysis.SYSTEM_PROMPT, "analyse"),
                      # first read (plain) and second read, so their cost and use can be told apart; both used to be "other"
                      (analysis.EXTRACT_PLAIN_SYSTEM_PROMPT, "read_first"), (analysis.REREAD_SYSTEM_PROMPT, "reread")]
        except Exception:
            pass
        try:
            import team
            table += [(team.ANALYST_SYSTEM, "analyst"), (team.DIAGRAMMER_SYSTEM, "diagram")]
        except Exception:
            pass
        try:
            from core.cobol.columns import COLUMN_REVIEW_SYSTEM
            from core.model.extract import STRUCTURE_SYSTEM
            from core.project import PROJECT_SYSTEM
            from core.extractors.ui import UI_SYSTEM
            from core.neighbor import SYSTEM as NEIGHBOR_SYSTEM
            table += [(NEIGHBOR_SYSTEM, "neighbor_reread")]
            table += [(COLUMN_REVIEW_SYSTEM, "column_review"), (STRUCTURE_SYSTEM, "structure"),
                      (PROJECT_SYSTEM, "project_map"), (UI_SYSTEM, "ui_screen")]
        except Exception:
            pass
        for module, names in (("core.analysis", (("EXTRACT_PLAIN_SYSTEM_PROMPT", "read_first"), ("REREAD_SYSTEM_PROMPT", "read_recheck"))),
                              ("core.deepdive", (("DEEP_SYSTEM", "deepdive"), ("REVIEW_SYSTEM", "deepdive_review"),
                                                 ("SYNTH_SYSTEM", "program_synthesis"))),
                              ("core.neighbor", (("SYSTEM", "neighbor_reread"),)),
                              ("core.report_review", (("SYSTEM", "report_reread"), ("PROGRAM_SYSTEM", "report_reread"))),
                              ("core.report_consistency", (("SYSTEM", "report_consistency"),)),
                              ("core.exec_summary", (("SYSTEM", "exec_summary"),)),
                              ("core.stamps_profile", (("SYSTEM", "stamps_profile"),)),
                              ("core.feedback", (("SYSTEM", "interpret_correction"),))):
            try:
                import importlib
                mod = importlib.import_module(module)
                table += [(getattr(mod, attr), name) for attr, name in names]
            except Exception:
                pass
        _STEPS = {text: name for text, name in table if isinstance(text, str)}
    return _STEPS


def step_for(system) -> str:
    if isinstance(system, list):
        system = "".join(b.get("text", "") for b in system if isinstance(b, dict))
    if not system:
        return "other"
    table = _step_table()
    if system in table:
        return table[system]
    for text, name in table.items():
        if system.startswith(text[:120]):
            return name
    return "other"


class BudgetExceeded(RuntimeError):
    pass


class Budget:
    """Per-program API spend cap. `spent` is what the program had already spent when the budget was attached."""

    def __init__(self, limit: float, spent: float = 0.0, warn_at: float = 0.8, on_warn=None):
        self.limit, self.base, self.warn_at, self.on_warn = float(limit), float(spent or 0), warn_at, on_warn
        self.warned = False

    def check(self, tracker):
        total = self.base + tracker.total_cost
        if total >= self.limit:
            raise BudgetExceeded(f"API budget reached: ${total:.2f} of ${self.limit:.2f} spent on this program. "
                                 f"Raise the budget in the program settings to continue.")
        if not self.warned and total >= self.warn_at * self.limit:
            self.warned = True
            if self.on_warn:
                self.on_warn(total, self.limit)


def program_budget(store):
    import os
    limit = store.get_meta("budget_usd")
    if limit in (None, "", 0):
        env = os.environ.get("CODESNAP_PROGRAM_BUDGET_USD")
        limit = float(env) if env else None
    return float(limit) if limit else None


_THREAD = threading.local()   # the file a thread is working for; worker pools started from it inherit it (BucketPool)


class BucketPool(ThreadPoolExecutor):
    """A thread pool whose workers charge their calls to the file of the thread that submitted the work, so several files can
    be analysed at once without their costs mixing."""
    def submit(self, fn, /, *args, **kwargs):
        bucket = getattr(_THREAD, "bucket", None)

        def run():
            before = getattr(_THREAD, "inherited", None)
            _THREAD.inherited = bucket
            try:
                return fn(*args, **kwargs)
            finally:
                _THREAD.inherited = before
        return super().submit(run)


class UsageTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self._records = []
        self.total_cost = 0.0
        self.budget = None
        self._local = threading.local()
        self.default_bucket = None
        self.on_record = None

    def bucket(self):
        return getattr(self._local, "bucket", None) or getattr(_THREAD, "inherited", None) or self.default_bucket

    def current_bucket(self):
        return getattr(self._local, "bucket", None) or self.default_bucket

    def set_thread_bucket(self, bucket):
        self._local.bucket = bucket
        _THREAD.bucket = bucket   # worker pools started from this thread (BucketPool) inherit it

    def record(self, step, model, usage, ms, ok=True, error=None, discount=1.0):
        input_tokens = getattr(usage, "input_tokens", None) if usage is not None else None
        output_tokens = getattr(usage, "output_tokens", None) if usage is not None else None
        created = getattr(usage, 'cache_creation_input_tokens', 0) or 0
        read = getattr(usage, 'cache_read_input_tokens', 0) or 0
        details = getattr(usage, 'cache_creation', None)
        hour = (details.get('ephemeral_1h_input_tokens', 0) if isinstance(details, dict)
                else getattr(details, 'ephemeral_1h_input_tokens', 0)) or 0
        hour = min(hour, created)
        billed_cost = cost(model, input_tokens, output_tokens, cache_write_tokens=created-hour,
                           cache_write_1h_tokens=hour, cache_read_tokens=read)
        if billed_cost is not None and discount != 1.0:
            billed_cost = round(billed_cost * discount, 6)
        if input_tokens is not None:
            input_tokens += created + read
        import uuid
        rec = {"call_id": uuid.uuid4().hex, "bucket": self.bucket(), "step": step, "model": model, "input_tokens": input_tokens,
               "output_tokens": output_tokens, "cost": billed_cost, "ms": ms,
               "cache_creation_input_tokens": created, "cache_read_input_tokens": read,
               "cache_creation_1h_input_tokens": hour,
               "ok": ok, "error": error}
        with self._lock:
            self._records.append(rec)
            self.total_cost += rec["cost"] or 0
        if self.on_record:
            self.on_record(rec)
        return rec

    def take(self, bucket=None, everything=False):
        with self._lock:
            keep, out = [], []
            for r in self._records:
                (out if everything or r["bucket"] == bucket else keep).append(r)
            self._records = keep
        return out

    def wrap(self, client):
        return TrackedClient(client, self)


def summarize(records) -> dict:
    out = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0, "by_step": {},
           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    for r in records:
        out["calls"] += 1
        out["input_tokens"] += r.get("input_tokens") or 0
        out["output_tokens"] += r.get("output_tokens") or 0
        out["cost"] += r.get("cost") or 0
        for key in ('cache_creation_input_tokens', 'cache_read_input_tokens'):
            out[key] += r.get(key) or 0
        step = out["by_step"].setdefault(r["step"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0})
        step["calls"] += 1
        step["input_tokens"] += r.get("input_tokens") or 0
        step["output_tokens"] += r.get("output_tokens") or 0
        step["cost"] += r.get("cost") or 0
    out["cost"] = round(out["cost"], 4)
    for step in out["by_step"].values():
        step["cost"] = round(step["cost"], 4)
    return out


# ── one limit on live calls in flight ───────────────────────────────────────────────────────────────────────────
# Files, windows and checks each run in their own thread pool, so their worker counts multiply. This caps the total, whatever
# the pools add up to, so the workers can be set high without sending more calls at once than the account's rate limits allow.
# Measured on the account: 10,000 requests, 10M input and 2M output tokens a minute. A review call is about 10k in and 4k out,
# so output tokens bind first, at roughly 100 calls in flight; 64 leaves comfortable room. Batch calls wait for their batch
# instead of holding a connection, so they are not counted.
def max_inflight() -> int:
    return max(1, int(os.environ.get("CODESNAP_MAX_INFLIGHT", "64")))


class FlightGate:
    def __init__(self):
        self._lock = threading.Condition()
        self.limit = None
        self.active = self.peak = self.rate_limited = self.calls = 0
        self.waited = 0.0

    def enter(self):
        began = time.monotonic()
        with self._lock:
            limit = self.limit = max_inflight()
            while self.active >= limit:
                self._lock.wait(1.0)
                limit = self.limit = max_inflight()
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
            self.waited += time.monotonic() - began

    def leave(self, error=None):
        with self._lock:
            self.active = max(0, self.active - 1)
            if error is not None and type(error).__name__ == "RateLimitError":
                self.rate_limited += 1
            self._lock.notify()

    def stats(self) -> dict:
        with self._lock:
            return {"cap": self.limit or max_inflight(), "peak_in_flight": self.peak, "calls": self.calls,
                    "seconds_waiting_for_a_slot": round(self.waited), "rate_limited": self.rate_limited}

    def reset(self):
        with self._lock:
            self.peak = self.active
            self.calls = self.rate_limited = 0
            self.waited = 0.0


FLIGHT = FlightGate()


def flight_stats() -> dict:
    return FLIGHT.stats()


class _TrackedMessages:
    def __init__(self, messages, tracker):
        self._messages = messages
        self._tracker = tracker

    def create(self, **kwargs):
        from core import capture_gate
        capture_gate.wait(program=getattr(self._tracker.budget, "program", None))
        if self._tracker.budget is not None:
            self._tracker.budget.check(self._tracker)
        began = time.monotonic()
        step = step_for(kwargs.get("system"))
        from core.promptguard import guard_request
        kwargs = cached_request(guard_request(kwargs))
        live = not getattr(self._messages, "is_batch", False)
        if live:
            FLIGHT.enter()
        failure = None
        try:
            with capture_gate.bound(getattr(self._tracker.budget, "program", None)):
                msg = self._messages.create(**kwargs)
        except Exception as exc:
            failure = exc
            self._tracker.record(step, kwargs.get("model"), None, int((time.monotonic() - began) * 1000),
                                 ok=False, error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if live:
                FLIGHT.leave(failure)
        record = self._tracker.record(step, getattr(msg, "model", None) or kwargs.get("model"), getattr(msg, "usage", None),
                             int((time.monotonic() - began) * 1000), discount=0.5 if getattr(self._messages, "is_batch", False) and not getattr(msg, "_codesnap_live", False) else 1.0,
                             ok=getattr(msg, "stop_reason", None) != "max_tokens",
                             error="output truncated (max_tokens)" if getattr(msg, "stop_reason", None) == "max_tokens" else None)
        if self._tracker.on_record:
            # Pydantic provider models accept private attributes via object assignment.
            object.__setattr__(msg, "_codesnap_usage_record", record)
        return msg

    def stream(self, **kwargs):
        """Budget-checked, usage-recorded streaming (used for large outputs)."""
        from core import capture_gate
        capture_gate.wait(program=getattr(self._tracker.budget, "program", None))
        if self._tracker.budget is not None:
            self._tracker.budget.check(self._tracker)
        step = step_for(kwargs.get("system"))
        from core.promptguard import guard_request
        kwargs = cached_request(guard_request(kwargs))
        return _TrackedStream(self._messages.stream(**kwargs), self._tracker, step, kwargs.get("model"))

    def __getattr__(self, name):
        return getattr(self._messages, name)


class _TrackedStream:
    def __init__(self, manager, tracker, step, model):
        self._manager, self._tracker, self._step, self._model = manager, tracker, step, model
        self._began = time.monotonic()
        self._recorded = False

    def _ms(self):
        return int((time.monotonic() - self._began) * 1000)

    def __enter__(self):
        self._stream = self._manager.__enter__()
        return self

    def get_final_message(self):
        msg = self._stream.get_final_message()
        truncated = getattr(msg, "stop_reason", None) == "max_tokens"
        self._recorded = True
        self._tracker.record(self._step, getattr(msg, "model", None) or self._model, getattr(msg, "usage", None), self._ms(),
                             ok=not truncated, error="output truncated (max_tokens)" if truncated else None)
        return msg

    def __exit__(self, exc_type, exc, tb):
        if exc is not None and not self._recorded:
            self._recorded = True
            self._tracker.record(self._step, self._model, None, self._ms(), ok=False, error=f"{exc_type.__name__}: {exc}")
        return self._manager.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._stream, name)


class TrackedClient:
    def __init__(self, client, tracker):
        self._client = client
        self.tracker = tracker
        from core import batching
        self.messages = _TrackedMessages(batching.BatchMessages.shared(client) if batching.enabled() else client.messages, tracker)

    def __getattr__(self, name):
        return getattr(self._client, name)


class SavedBudget:
    """Check durable spending before every call, including calls made by another worker."""
    FRESH_FOR = 2.0      # seconds a passing check is trusted; every call used to open the program database, which is slow with many in flight

    def __init__(self, program):
        self.program = program
        self._passed_at = 0.0

    def check(self, tracker):
        if time.monotonic() - self._passed_at < self.FRESH_FOR:
            return
        from core.model import ProgramStore
        with ProgramStore.open(self.program) as store:
            limit = program_budget(store)
            spent = store.usage()["cost"]
        if not limit or spent < 0.9 * limit:      # near the budget every call is checked, so the limit is never overshot by a cached pass
            self._passed_at = time.monotonic()
        if limit and spent >= limit:
            raise BudgetExceeded(f"API budget reached: ${spent:.2f} of ${limit:.2f} spent on this program.")


def persist_record(program, record, artifact_id=None):
    from core.model import ProgramStore
    with ProgramStore.open(program) as store:
        store.log_usage_record(record, artifact_id=artifact_id)


def program_client(program, client):
    tracker = UsageTracker()
    tracker.budget = SavedBudget(program)
    tracker.budget.check(tracker)
    tracker.on_record = lambda record: persist_record(program, record)
    return tracker.wrap(client)
