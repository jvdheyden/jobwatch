"""Track-scoped hints from published enumeration, with an unpublished journal."""

from __future__ import annotations

import hashlib
import json
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from discover.core import EnumerationOutcome, SourceConfig
from source_config import file_lock, write_json_atomic


MAX_QUERIES = 64
MAX_HOLES = 64
MAX_POSITION = 200_000
MAX_AGE = 7 * 86400
RECONCILIATION_INTERVAL = 4
VERSION = 2

active_progress: ContextVar[Progress | None] = ContextVar("discovery_progress", default=None)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass
class QueryProgress:
    next_position: int
    overlap: int
    boundary: str
    total: int | None
    outcome: EnumerationOutcome
    holes: list[int] = field(default_factory=list)
    observed_at: float = 0
    skip_count: int = 0
    head_digest: str = ""


def read_record(path: Path) -> dict:
    try:
        if path.stat().st_size <= 256 * 1024:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and data.get("version") == VERSION:
                return data
    except (OSError, ValueError):
        pass
    return {}


def read_queries(queries, now: float) -> tuple[dict[str, QueryProgress], set[str]]:
    result = {}
    expired = set()
    if not isinstance(queries, dict) or len(queries) > MAX_QUERIES:
        return result, expired
    for key, value in queries.items():
        try:
            query = QueryProgress(**value)
            query.outcome = EnumerationOutcome(query.outcome)
            if not isinstance(query.holes, list) or len(query.holes) > MAX_HOLES:
                continue
            positions = [query.next_position, query.overlap, query.skip_count, *query.holes]
            age = now - query.observed_at
            if (not all(type(n) is int and 0 <= n <= MAX_POSITION for n in positions)
                    or query.overlap > query.next_position
                    or not 0 <= age < float("inf")
                    or not all(isinstance(value, str) and len(value) <= 64 for value in (query.boundary, query.head_digest))
                    or (query.total is not None and (type(query.total) is not int or not 0 <= query.total <= MAX_POSITION))):
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        if age <= MAX_AGE:
            result[key] = query
        else:
            expired.add(key)
    return result, expired


class Progress:
    """Only snapshots that made it to both output paths may advance continuation."""

    def __init__(self, root: Path, track: str, source: SourceConfig, terms: list[str], match_rules: bytes,
                 *, wall=time.time):
        self.path = root / "progress" / digest(track) / (digest(source.source_id or source.source) + ".json")
        self.fingerprint = digest([VERSION, source.discovery_mode, source.url, terms, source.filters,
                                   hashlib.sha256(match_rules).hexdigest()])
        self.wall = wall
        self.generation = uuid4().hex
        self.cycle = 0
        self.previous: dict[str, QueryProgress] = {}
        self.current: dict[str, QueryProgress] = {}
        self.expired: set[str] = set()
        self.head_digests: dict[str, str] = {}
        self.repaired_holes: dict[str, set[int]] = {}
        self.finished: set[str] = set()
        self.error = ""
        self.started = False
        self.attempted = False

    def begin(self) -> None:
        if self.started:
            return
        self.started = True
        try:
            with file_lock(self.path):
                record = read_record(self.path)
                now = self.wall()
                stamp = record.get("published_at")
                if (record.get("fingerprint") == self.fingerprint and type(stamp) in (float, int)
                        and 0 <= now - stamp <= MAX_AGE):
                    self.previous, self.expired = read_queries(record.get("published"), now)
                    cycle = record.get("cycle")
                    if type(cycle) is int and 0 <= cycle < MAX_POSITION:
                        self.cycle = cycle
                write_json_atomic(self.path, {
                    "version": VERSION, "fingerprint": self.fingerprint, "generation": self.generation,
                    "published_at": stamp if self.previous else now,
                    "cycle": self.cycle,
                    "published": {key: asdict(value) for key, value in self.previous.items()},
                })
        except OSError as exc:
            self.error = type(exc).__name__

    @property
    def reconciling(self) -> bool:
        return self.cycle > 0 and self.cycle % RECONCILIATION_INTERVAL == 0

    def hint(self, query: str, *, replay: bool = False) -> QueryProgress | None:
        self.begin()
        return self.previous.get(digest(query)) if replay or not self.reconciling else None

    def prioritize(self, queries: list[str]) -> list[str]:
        self.begin()
        # A clean scan uses a separate turn. The next continuation starts with
        # the same position in the rotation, even when the intervals coincide.
        turn = self.cycle - max(0, (self.cycle - 1) // RECONCILIATION_INTERVAL)

        def priority(item: tuple[int, str]) -> tuple[int, int]:
            index, query = item
            hint = self.hint(query, replay=True)
            if hint and hint.outcome == EnumerationOutcome.SKIPPED:
                return 0, -hint.skip_count
            if hint or digest(query) in self.expired:
                # Rotate unfinished terms, including searches that have to
                # rebuild an expired paging hint from their fresh first page.
                return 1, (index - turn) % len(queries)
            return 2, index

        return [query for _, query in sorted(enumerate(queries), key=priority)]

    def observe(
        self, query: str, position: int, following: int, ids, total: int | None, *, first_page: bool = False,
    ) -> None:
        key = digest(query)
        hint = self.hint(query, replay=True)
        if first_page:
            ids = list(ids)
            self.head_digests[key] = digest([ids, total])
        if self.reconciling and hint and position in hint.holes:
            self.repaired_holes.setdefault(key, set()).add(position)
        previous = self.current.get(key) or hint
        if previous and following <= previous.next_position:
            return
        self._save(key, QueryProgress(
            following, position, digest(list(ids)), total, EnumerationOutcome.INTERRUPTED,
            observed_at=self.wall(), head_digest=self.head_digests.get(key, ""),
        ))

    def finish(self, query: str, outcome: EnumerationOutcome, holes: list[int], *, reconcile=False) -> None:
        self.begin()
        key = digest(query)
        self.finished.add(key)
        self.attempted |= outcome != EnumerationOutcome.SKIPPED
        if outcome in {EnumerationOutcome.EMPTY, EnumerationOutcome.EXHAUSTED} or reconcile:
            self.current.pop(key, None)
            self._write()
            return
        current = self.current.get(key)
        hint = self.previous.get(key)
        if outcome == EnumerationOutcome.SKIPPED and hint:
            self._save(key, replace(hint, outcome=outcome, skip_count=min(MAX_POSITION, hint.skip_count + 1)))
            return
        previous = current or hint
        outstanding = set(holes)
        if self.reconciling and hint:
            # Refresh failures in the old prefix stay visible in this snapshot.
            # Only known holes and failures at or beyond the frontier guide the next jump.
            outstanding = {position for position in outstanding if position >= hint.next_position}
            outstanding.update(set(hint.holes) - self.repaired_holes.get(key, set()))
        holes = sorted(outstanding)[:MAX_HOLES]
        if previous:
            # Fresh evidence of the same head keeps this search active. The
            # saved overlap is still checked before advancing on later runs.
            same_head = previous.head_digest and self.head_digests.get(key) == previous.head_digest
            observed_at = self.wall() if same_head else previous.observed_at
            progress = replace(previous, outcome=outcome, holes=holes, skip_count=0, observed_at=observed_at)
        else:
            progress = QueryProgress(
                0, 0, "", None, outcome, holes, observed_at=self.wall(),
                skip_count=int(outcome == EnumerationOutcome.SKIPPED),
            )
        self._save(key, progress)

    def publish(self) -> None:
        if self.finished:
            self._write(publish=True)

    def _save(self, key: str, value: QueryProgress) -> None:
        if (key in self.current or len(self.current) < MAX_QUERIES) and value.next_position <= MAX_POSITION:
            self.current[key] = value
            self._write()

    def _write(self, *, publish=False) -> None:
        if self.error:
            return
        try:
            with file_lock(self.path):
                record = read_record(self.path)
                if record.get("generation") != self.generation:
                    return
                current = {key: asdict(value) for key, value in self.current.items()}
                if publish:
                    for key, hint in self.previous.items():
                        if key not in self.finished and len(current) < MAX_QUERIES:
                            current[key] = asdict(hint)
                    cycle = (self.cycle + self.attempted) % MAX_POSITION if current else 0
                    record.update(published=current, published_at=self.wall(), cycle=cycle)
                    record.pop("staged", None)
                else:
                    record["staged"] = current
                write_json_atomic(self.path, record)
        except OSError as exc:
            self.error = type(exc).__name__
