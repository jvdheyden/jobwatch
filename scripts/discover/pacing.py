"""Origin-wide request reservations for discovery and enrichment."""

from __future__ import annotations

import hashlib
import json
import math
import random
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from source_config import file_lock, write_json_atomic


class RequestDeferred(Exception):
    """The request cannot start within the current budget."""


class RequestLimitReached(RequestDeferred):
    """The physical request count reached its ceiling."""


class RouteDenied(Exception):
    """This path already returned an access denial in this invocation."""


@dataclass
class RequestBudget:
    cooldown: float = 10.0
    deadline: float = math.inf
    requests: float = math.inf


policy_context: ContextVar[RequestPolicy | None] = ContextVar("discovery_http_policy", default=None)
budget_context: ContextVar[RequestBudget | None] = ContextVar("discovery_http_budget", default=None)


@contextmanager
def request_budget(cooldown: float | None = None, *, deadline=math.inf, requests=math.inf):
    parent = budget_context.get()
    if parent:
        deadline = min(parent.deadline, deadline)
        requests = min(parent.requests, requests)
    wait = cooldown if cooldown is not None else (parent.cooldown if parent else 10.0)
    budget = RequestBudget(wait, deadline, requests)
    token = budget_context.set(budget)
    policy_token = policy_context.set(RequestPolicy()) if policy_context.get() is None else None
    try:
        yield budget
    finally:
        if parent:
            if math.isfinite(parent.requests):
                parent.requests -= requests - budget.requests
            if cooldown is None:
                parent.cooldown = budget.cooldown
        budget_context.reset(token)
        if policy_token is not None:
            policy_context.reset(policy_token)


def origin_key(url: str) -> str:
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{parsed.hostname}:{port}"


class RequestPolicy:
    def __init__(self, path: Path | None = None, *, wall=None, monotonic=None, sleep=None, jitter=None):
        self.path = path
        self.wall = wall or time.time
        self.monotonic = monotonic or time.monotonic
        self.sleep = sleep or time.sleep
        self.jitter = jitter or (lambda: random.uniform(0.8, 1.2))
        self.origins: dict[str, dict] = {}
        self.denied: set[tuple[str, str]] = set()
        self.requests = 0
        self.waited = 0.0

    @contextmanager
    def _timing(self, origin: str):
        path = self.path / (hashlib.sha256(origin.encode()).hexdigest() + ".json") if self.path else None
        with file_lock(path) if path else nullcontext():
            state = self.origins.get(origin, {}) if path is None else {}
            if path:
                try:
                    if path.stat().st_size <= 1024:
                        state = json.loads(path.read_text())
                except (OSError, ValueError):
                    pass
            if (not isinstance(state, dict) or state.get("version") != 1
                    or any(type(state.get(k)) not in (int, float) or not math.isfinite(state[k])
                           for k in ("next", "until", "strikes", "updated", "generation"))
                    or not 0 <= state["strikes"] <= 8):
                state = dict(version=1, next=0, until=0, strikes=0, updated=0, generation=0)
            original = state.copy()
            yield state
            if state != original:
                if path:
                    write_json_atomic(path, state)
                else:
                    self.origins[origin] = state

    def reserve(
        self, url: str, timeout: float, budget: RequestBudget, interval: float, *, not_before: float = 0,
    ) -> tuple[int, float]:
        origin = origin_key(url)
        if (origin, urlsplit(url).path) in self.denied:
            raise RouteDenied("Request path denied earlier in this run")
        while True:
            if budget.requests <= 0:
                raise RequestLimitReached("Physical request budget exhausted")
            with self._timing(origin) as state:
                remaining = budget.deadline - self.monotonic()
                if remaining <= 0:
                    raise RequestDeferred("Request deadline reached")
                now = self.wall()
                cooling = max(0, state["until"] - now, not_before - now)
                spacing = state["next"] - now
                delay = max(cooling, spacing if spacing <= 2.000001 else 0)
                if delay <= 0.000001:
                    if now - state["updated"] > 300:
                        state["strikes"] = 0
                    spacing = min(2.0, interval * (1 + state["strikes"]))
                    state["next"] = now + spacing
                    budget.requests -= 1
                    self.requests += 1
                    return state["generation"], min(timeout, remaining)
            if cooling > budget.cooldown or delay >= remaining:
                raise RequestDeferred("Origin cooldown or spacing exceeds the remaining request budget")
            self.sleep(delay)
            self.waited += delay
            budget.cooldown -= cooling

    def backoff(self, url: str, delay: float | None = None, *, increase: bool = True):
        with self._timing(origin_key(url)) as state:
            now = self.wall()
            strikes = state["strikes"] if now - state["updated"] <= 300 else 0
            if delay is None:
                delay = min(4, 0.5 * 2 ** strikes) * self.jitter()
            state["until"] = max(state["until"], now + delay)
            state["updated"] = now
            state["generation"] += 1
            if increase:
                state["strikes"] = min(8, strikes + 1)

    def success(self, url: str, generation: int):
        with self._timing(origin_key(url)) as state:
            if generation == state["generation"] and state["strikes"]:
                state["strikes"] //= 2

    def deny(self, url: str):
        self.denied.add((origin_key(url), urlsplit(url).path))
