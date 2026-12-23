"""Reconciliation, quarantine reasons, derived markers and full accounting."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from gameday.audit import admission, check_order, period_totals, reference_problems
from gameday.build import BuildError, build_snapshot
from gameday.domain import Kind
from gameday.normalize import ProblemCode, ordered_events
from gameday.providers.fixture import ATTRIBUTION, FixtureProvider


@pytest.fixture
def variants(fixture_path: Path):
    provider = FixtureProvider(fixture_path, "variants")
    pairs = {meta.game_id: (meta, reference) for meta, reference in provider.games()}

    def audit(name: str, **reference_changes: object):
        meta, reference = pairs[name]
        game = ordered_events(
            name, provider.plays(name), home_id=meta.home_id, away_id=meta.away_id
        )
        return admission(meta, replace(reference, **reference_changes), game)  # type: ignore[arg-type]

    audit.pairs = pairs  # type: ignore[attr-defined]
    return audit


def test_good_streams_are_admitted_with_exact_periods(variants, expected) -> None:
    for name, wanted in expected["variants"].items():
        record = variants(name)
        assert record.admitted, (name, record.codes)
        assert [list(p) for p in zip(record.computed_home, record.computed_away, strict=True)] == (
            wanted["periods"]
        )


def test_bad_streams_are_quarantined_for_the_right_reasons(variants, expected) -> None:
    for name, codes in expected["rejected"].items():
        record = variants(name)
        assert not record.admitted, name
        assert list(record.codes) == codes, name


def test_every_fixture_variant_has_an_expectation(variants, expected) -> None:
    assert set(variants.pairs) == set(expected["variants"]) | set(expected["rejected"])


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"completed": False}, ProblemCode.NOT_COMPLETED),
        ({"home_periods": ()}, ProblemCode.REFERENCE_MISSING),
        ({"home_periods": (2, 2, 3)}, ProblemCode.REFERENCE_INCONSISTENT),
        ({"home_total": 13}, ProblemCode.REFERENCE_INCONSISTENT),
        ({"home_periods": (2, 2, 4, 4)}, ProblemCode.PERIOD_TOTAL),
    ],
)
def test_reference_problems_block_admission(variants, changes, code) -> None:
    record = variants("var-neither", **changes)
    assert not record.admitted
    assert code.value in record.codes


def test_scope_tip_and_identity_checks(variants) -> None:
    meta, reference = variants.pairs["var-neither"]
    provider_rows = ()
    for changes, code in (
        ({"regular": False}, "OUT_OF_SCOPE"),
        ({"tip_utc": None}, "BAD_TIP"),
        ({"away_id": meta.home_id}, "SAME_TEAM"),
        ({"away_short": meta.home_short}, "SAME_TEAM"),
    ):
        game = ordered_events("x", provider_rows, home_id="a", away_id="b")
        assert code in admission(replace(meta, **changes), reference, game).codes


def test_overtime_requires_a_level_score_and_a_tie_requires_overtime(variants) -> None:
    longer = variants("var-neither", home_periods=(2, 2, 3, 5, 0), away_periods=(3, 0, 3, 3, 0))
    assert "PERIOD_COUNT" in longer.codes
    level = variants("var-bad-level-final")
    assert "TIE_RULE" in level.codes


def test_derived_marker_is_accepted_only_with_matching_totals(variants) -> None:
    assert variants("var-no-marker").admitted
    wrong = variants("var-no-marker", away_periods=(0, 1, 1, 0))
    assert {"PERIOD_TOTAL", "MISSING_PERIOD_END"} <= set(wrong.codes)


def test_order_recheck_does_not_trust_the_normalizer(make_events) -> None:
    events = make_events("5:00 H SCORE 2", "0:0.0 - END_PERIOD", "Q2", "4:00 A MISS",
                         "0:0.0 - END_PERIOD")  # fmt: skip
    assert check_order(events) == []
    assert check_order(events[1:])[0].code == ProblemCode.SEQUENCE
    assert check_order(events[:3])[-1].code == ProblemCode.MISSING_PERIOD_END
    reopened = make_events("0:0.0 - END_PERIOD", "0:0.0 H MISS", "0:0.0 - END_PERIOD")
    assert "follows" in check_order(reopened)[0].detail
    assert period_totals(events) == ((2, 0), (0, 0))


def test_reference_check_is_usable_without_plays(variants) -> None:
    _meta, reference = variants.pairs["var-neither"]
    assert reference_problems(reference) == []
    assert reference_problems(replace(reference, home_total=9, away_total=9))


def test_build_accounts_for_every_scheduled_game(fixture_path: Path, tmp_path: Path) -> None:
    summary = build_snapshot(
        FixtureProvider(fixture_path, "variants"),
        tmp_path / "v.sqlite",
        snapshot="v1",
        attribution=ATTRIBUTION,
        display_mode="synthetic",
        channels=["local"],
        audit_path=tmp_path / "v.audit.jsonl",
    )
    assert summary.scheduled == summary.admitted + sum(summary.excluded.values())
    records = [json.loads(line) for line in (tmp_path / "v.audit.jsonl").read_text().splitlines()]
    assert len(records) == summary.scheduled
    rejected = next(r for r in records if r["game_id"] == "var-bad-missing-score")
    assert rejected["reference"]["home"] == [2, 2, 3, 5]
    assert rejected["computed"]["away"] == [3, 0, 0, 3]
    assert rejected["problems"][0]["detail"].startswith("period 3 adds 3-0")


class _Broken(FixtureProvider):
    def plays(self, game_id: str):
        for row in super().plays(game_id):
            yield replace(row, points=0) if row.kind == Kind.SCORE else row


def test_build_refuses_when_nothing_passes_and_keeps_the_old_file(
    fixture_path: Path, tmp_path: Path
) -> None:
    target = tmp_path / "keep.sqlite"
    target.write_bytes(b"previous")
    with pytest.raises(BuildError, match="no game passed"):
        build_snapshot(
            _Broken(fixture_path),
            target,
            snapshot="x1",
            attribution=ATTRIBUTION,
            display_mode="synthetic",
            channels=["local"],
        )
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]
