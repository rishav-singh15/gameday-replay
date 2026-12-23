"""Every number in a draft has a fact, and edits are never called verified."""

from __future__ import annotations

import pytest

from gameday import content
from gameday.content import ContentError, Draft, DraftKind, Fact
from gameday.preview import Story


def test_recap_matches_the_documented_example(service) -> None:
    view = service.report(service.project("syn-1", "demo1", 410))
    assert view.recap.text == (
        "Harbor finished ahead 78–74. Harbor scored eight unanswered points."
    )
    assert view.recap.fact_refs == ("final", "longest_run")
    assert view.recap.facts[1].refs == ("#214", "#226")
    assert len(view.recap.text) <= content.CAPTION_LIMIT
    assert view.recap.template_v == "c1"


def test_overtime_recap_says_so(service, variant_bundle, open_service) -> None:
    view = service.report(service.project("syn-2", "demo1", 451))
    assert view.recap.text.startswith("Lantern finished ahead 84–81 in overtime.")
    other = open_service(variant_bundle)
    double = other.report(other.project("var-double-ot", "var1", 15)).recap
    assert double.text == "Harbor finished ahead 9–8 after two overtimes."


def test_short_runs_are_omitted_not_padded(variant_bundle, open_service) -> None:
    service = open_service(variant_bundle)
    recap = service.report(service.project("var-neither", "var1", 17)).recap
    assert "unanswered" not in recap.text
    assert recap.fact_refs == ("final",)


def test_pick_draft_carries_the_question_and_a_replay_label(service) -> None:
    pick = service.project("syn-1", "demo1", 18).picks[1]
    draft = content.render_pick(pick, "Harbor", "Ridge")
    assert draft.text == (
        "Replay pick at Q1 6:00: Harbor 10–8 Ridge. Six unanswered points and a new lead. "
        "Who scores the next point before this period ends? Harbor / Ridge / Neither."
    )
    assert "live" not in draft.text.lower()
    routine = service.project("syn-2", "demo1", 27).picks[1]
    text = content.render_pick(routine, "Lantern", "Summit").text
    assert "Lantern 13–9 Summit. Who scores" in text
    pregame = content.render_pick(service.project("syn-1", "demo1", 0).picks[0], "Harbor", "Ridge")
    assert pregame.text == (
        "Replay pick, before tip. Who wins, including overtime? Harbor / Ridge."
    )


def test_preview_drafts(service) -> None:
    for game_id in ("syn-1", "syn-2"):
        view = service.get_preview(game_id, "demo1")
        draft = content.render_preview(view.story, view.game.home.name, view.game.away.name)
        assert draft.text == view.story.text
        assert all(fact.refs == view.story.facts for fact in draft.facts)
    empty = content.render_preview(
        Story("Season history unavailable for this matchup.", ()), "Harbor", "Ridge"
    )
    assert empty.text == "Harbor against Ridge. Season history unavailable for this matchup."


def test_every_offer_in_every_fixture_game_renders(variant_bundle, open_service, expected) -> None:
    service = open_service(variant_bundle)
    for game_id, wanted in expected["variants"].items():
        projection = service.project(game_id, "var1", wanted["events"])
        for pick in projection.picks:
            content.render_pick(pick, "Harbor", "Ridge")
        assert service.report(projection).recap.text


FACTS = (
    Fact("final", "78–74", "points", "Harbor", 410, ("#410",)),
    Fact("run", "eight", "points", "Harbor", 410, ("#226",)),
    Fact("moment", "Q1 6:00", "clock", "game", 18, ("#18",)),
)


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        ("Harbor finished ahead 78–74.", ()),
        ("Harbor won 78–74 with EIGHT straight at Q1 6:00.", ()),
        ("Harbor finished ahead 79–74.", ("79–74",)),
        ("Harbor 78 Ridge 74", ("78", "74")),
        ("They scored nine unanswered.", ("nine",)),
        ("Then 178–74 and 78–740", ("178–74", "78–740")),
        ("At Q1 6:001", ("1", "6:001")),
        ("Nobody blinked in the weighted finish.", ()),
    ],
)
def test_number_checker_is_exact(text: str, extra: tuple[str, ...]) -> None:
    found = content.unsupported_numbers(text, FACTS)
    if extra:
        assert found, text
        assert set("".join(extra)) & set("".join(found))
    else:
        assert found == ()


def test_validation_rejects_a_number_without_a_fact() -> None:
    with pytest.raises(ContentError, match="unsupported"):
        content.validate_facts(Draft(DraftKind.RECAP, 1, "Harbor by 5.", FACTS))


def test_long_recap_is_refused(service) -> None:
    report = service.report(service.project("syn-1", "demo1", 410)).report
    with pytest.raises(ContentError, match="longer than a caption"):
        content.render_recap(report, "H" * 200, "Ridge")


def test_export_keeps_credit_and_marks_edits() -> None:
    verified = content.export_text(
        "Harbor finished ahead 78–74.", attribution="Credit line", mode_label="Synthetic example",
        edited=False, facts=FACTS[:1],
    )  # fmt: skip
    assert "Credit line" in verified
    assert "Fact final: 78–74 (#410)" in verified
    edited = content.export_text(
        "Harbor <b>won</b>\x00 by 9\x1b[31m", attribution="Credit line",
        mode_label="Synthetic example", edited=True, facts=FACTS,
    )  # fmt: skip
    assert "not re-verified" in edited
    assert "Fact final" not in edited
    assert "\x00" not in edited
    assert "\x1b" not in edited


def test_labels_and_return_question() -> None:
    labels = [content.option_label(c, "Harbor", "Ridge") for c in ("H", "A", "N", None)]
    assert labels == ["Harbor", "Ridge", "Neither", "Skipped"]
    assert content.render_return_question(410).text == content.RETURN_QUESTION
