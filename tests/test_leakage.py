"""Release blocker: changing the future must not change anything already shown.

For a cursor k the tests capture everything a viewer or client can see, then rewrite the events
after k in hostile ways and replay to exactly k again. Outputs must be byte-identical. A spy
reader proves that nothing past the requested cursor is even read.
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from gameday import content, replay
from gameday.config import PRIVATE_DIR
from gameday.domain import MAX_EVENTS, Event, Kind, Side, clock_label
from gameday.preview import Preview
from gameday.service import Service
from gameday.store import GameRow, SnapshotStore, open_bundle, read_descriptor

pytestmark = pytest.mark.leakage

FORBIDDEN_WORDS = ("final", "winner", "total", "overtime", "result")


class MemoryReader:
    """Serves one snapshot with a replaced event stream, and records every read."""

    def __init__(self, base: SnapshotStore, streams: dict[str, tuple[Event, ...]]) -> None:
        self.base = base
        self.streams = streams
        self.reads: list[tuple[str, int, int]] = []

    def list_games(self) -> tuple[GameRow, ...]:
        return self.base.list_games()

    def get_preview(self, game_id: str) -> tuple[str, Preview] | None:
        return self.base.get_preview(game_id)

    def read_range(self, game_id: str, after: int, through: int) -> tuple[Event, ...]:
        self.reads.append((game_id, after, through))
        return tuple(e for e in self.streams[game_id] if after < e.seq <= through)


def visible(service: Service, game_id: str, cursor: int) -> str:
    """Canonical text of everything exposed at a cursor, through every public path."""
    version = service.snapshot
    projection = service.project(game_id, version, cursor)
    page = service.event_page(game_id, version, after=max(0, cursor - 100), at=cursor, limit=100)
    game = service.game(game_id, version)
    preview = service.get_preview(game_id, version)
    document = {
        "projection": asdict(projection),
        "events": [asdict(event) for event in page.items],
        "next_after": page.next_after,
        "drafts": [
            asdict(content.render_pick(pick, game.home.name, game.away.name))
            for pick in projection.picks
        ],
        "preview": [preview.story.text, preview.preview.to_json()],
        "catalog": [g.id for g in service.catalog(version, 0, 25).items],
    }
    return json.dumps(document, sort_keys=True, default=str)


def mutate(events: tuple[Event, ...], cursor: int, how: str) -> tuple[Event, ...]:
    """Keep ``1..cursor`` and rewrite the rest."""
    past, future = events[:cursor], list(events[cursor:])
    if how == "truncate":
        return past
    if how == "swap_sides":
        future = [replace(e, side=e.side.other if e.side else None) for e in future]
    elif how == "burst":
        future = [
            replace(e, kind=Kind.SCORE, side=Side.A, points=3)
            if e.kind not in (Kind.END_PERIOD, Kind.FINAL)
            else e
            for e in future
        ]
    elif how == "drought":
        future = [
            replace(e, kind=Kind.MISS, points=0) if e.kind == Kind.SCORE else e for e in future
        ]
    elif how == "scramble":
        random.Random(173).shuffle(future)  # noqa: S311 - reproducible test data
        future = [replace(e, seq=cursor + i) for i, e in enumerate(future, start=1)]
    elif how == "early_final":
        last = past[-1] if past else events[0]
        future = [
            Event(last.game_id, cursor + 1, "x1", last.period, 0, Kind.END_PERIOD),
            Event(last.game_id, cursor + 2, "x2", last.period, 0, Kind.FINAL),
        ]
    elif how == "relabel":
        future = [replace(e, player="Someone Else", source_key=f"zz{e.seq}") for e in future]
    return (*past, *future)


MUTATIONS = ("truncate", "swap_sides", "burst", "drought", "scramble", "early_final", "relabel")


def _compare(store: SnapshotStore, descriptor, game_id: str, cursors, events) -> None:
    baseline = Service(MemoryReader(store, {game_id: events}), descriptor)
    for cursor in cursors:
        wanted = visible(baseline, game_id, cursor)
        for how in MUTATIONS:
            reader = MemoryReader(store, {game_id: mutate(events, cursor, how)})
            assert visible(Service(reader, descriptor), game_id, cursor) == wanted, (
                game_id, cursor, how,
            )  # fmt: skip
            assert all(through <= cursor for _, _, through in reader.reads), (cursor, how)


@pytest.mark.parametrize(("game_id", "total"), [("syn-1", 410), ("syn-2", 451)])
def test_future_mutations_change_nothing_already_shown(service, game_id: str, total: int) -> None:
    store = service._reader
    events = store.read_range(game_id, 0, MAX_EVENTS)
    important = {0, 1, 17, 18, 19, 20, 21, 26, 27, 30, 213, 214, 226, 389, 390, total - 1}
    rng = random.Random(173)  # noqa: S311 - reproducible sample
    cursors = sorted(important | set(rng.sample(range(total), 24)))
    _compare(store, service.descriptor, game_id, cursors, events)


def test_every_cursor_of_the_edge_case_games(variant_bundle, open_service, expected) -> None:
    service = open_service(variant_bundle)
    store = service._reader
    for game_id, wanted in expected["variants"].items():
        events = store.read_range(game_id, 0, MAX_EVENTS)
        _compare(store, service.descriptor, game_id, range(wanted["events"]), events)


def test_same_clock_neighbours_are_not_peeked_at(variant_bundle, open_service) -> None:
    """The and-one free throw shares a clock with the basket that opens the question."""
    service = open_service(variant_bundle)
    at_offer = service.project("var-and-one", "var1", 2)
    assert at_offer.pending is not None
    assert (at_offer.state.h, at_offer.state.a) == (2, 0)
    assert at_offer.track.run == 2


def test_the_session_reads_one_event_at_a_time_and_stops_at_the_question(service) -> None:
    store = service._reader
    events = store.read_range("syn-1", 0, MAX_EVENTS)
    reader = MemoryReader(store, {"syn-1": events})
    spied = Service(reader, service.descriptor)
    session = replay.start(replay.new_session("demo1", "syn-1", epoch=1), None, 0.0)
    session = spied.next_batch(session, epoch=1, cursor=0, budget=400, now=0.0)
    assert session.cursor == 18
    assert reader.reads == [("syn-1", k, k + 1) for k in range(18)]


def test_waiting_at_the_end_of_a_prefix_is_not_an_ending(service) -> None:
    """A paused prefix looks the same whether or not more events exist."""
    store = service._reader
    events = store.read_range("syn-1", 0, MAX_EVENTS)
    short = Service(MemoryReader(store, {"syn-1": events[:200]}), service.descriptor)
    assert visible(short, "syn-1", 200) == visible(service, "syn-1", 200)


def test_catalog_and_preview_expose_no_outcome(service) -> None:
    for game in service.catalog("demo1", 0, 25).items:
        keys = set(asdict(game)) | set(asdict(service.get_preview(game.id, "demo1").preview))
        assert not {k for k in keys if any(word in k for word in FORBIDDEN_WORDS)}
    text = json.dumps(asdict(service.project("syn-1", "demo1", 200)), default=str)
    assert "gd-final" not in text
    assert clock_label(0) not in json.dumps(service.catalog("demo1").items, default=str)


@pytest.mark.historical
def test_future_mutations_on_real_games(historical_inputs: Path) -> None:
    """A fixed-seed sample of audited historical games and cursors."""
    path = PRIVATE_DIR / "season.sqlite"
    if not path.is_file():
        pytest.skip("BLOCKED: build data/private/season.sqlite first")
    from datetime import UTC, datetime

    sidecar = path.with_suffix(".json")
    store, descriptor = open_bundle(
        path,
        sidecar,
        mode=read_descriptor(sidecar).mode,
        channel="local",
        today=datetime.now(UTC).date(),
    )
    rng = random.Random(173)  # noqa: S311 - reproducible sample
    for game_id in rng.sample(sorted(descriptor.games), 6):
        single = descriptor.model_copy(update={"games": [game_id]})
        events = store.read_range(game_id, 0, MAX_EVENTS)
        _compare(store, single, game_id, sorted(rng.sample(range(len(events)), 5)), events)
