"""Editorial drafts built from typed facts and fixed templates.

Invariants:
- A draft is a pure function of the template version, the allowed facts and the cursor.
- Every number in a draft must be the exact text of one of its facts. :func:`validate_facts`
  removes the fact texts and fails if any digit or number word is left over.
- A missing fact drops its clause or disables the template. Nothing is approximated.
- Drafts never say or imply that a recording is live, and nothing here publishes anything.
- Text edited by a person is never described as verified.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from gameday.domain import (
    NEITHER,
    TEMPLATE_VERSION,
    Pick,
    Side,
    clock_label,
    number_word,
    period_label,
)
from gameday.preview import Story
from gameday.reports import Report

__all__ = [
    "CAPTION_LIMIT",
    "RETURN_QUESTION",
    "ContentError",
    "Draft",
    "DraftKind",
    "Fact",
    "export_text",
    "option_label",
    "render_pick",
    "render_preview",
    "render_recap",
    "render_return_question",
    "unsupported_numbers",
    "validate_facts",
]

CAPTION_LIMIT = 280
RECAP_RUN_MINIMUM = 6
RETURN_QUESTION = "Which moment changed how you saw this matchup?"

_NUMBER_WORDS = "|".join(number_word(n) for n in range(21))
_NUMBER = re.compile(rf"\d+(?:[.:–-]\d+)*|\b(?:{_NUMBER_WORDS})\b", re.IGNORECASE)


class ContentError(ValueError):
    """A draft contains something its facts do not support."""


class DraftKind(StrEnum):
    PREVIEW = "preview"
    PICK = "pick"
    RECAP = "recap"
    RETURN = "return"


@dataclass(frozen=True, slots=True)
class Fact:
    """One verified value. ``text`` is exactly how it may appear; ``refs`` point to its source."""

    id: str
    text: str
    unit: str
    subject: str
    as_of: int
    refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Draft:
    kind: DraftKind
    as_of: int
    text: str
    facts: tuple[Fact, ...]
    template_v: str = TEMPLATE_VERSION

    @property
    def fact_refs(self) -> tuple[str, ...]:
        return tuple(fact.id for fact in self.facts)


def unsupported_numbers(text: str, facts: Iterable[Fact]) -> tuple[str, ...]:
    """Numbers in ``text`` that are not part of any fact, in order of appearance."""
    remaining = text
    for fact in sorted(facts, key=lambda f: len(f.text), reverse=True):
        if fact.text:
            remaining = re.sub(
                rf"(?<![\w.–]){re.escape(fact.text)}(?![\w–])", " ", remaining, flags=re.IGNORECASE
            )
    return tuple(match.group(0) for match in _NUMBER.finditer(remaining))


def validate_facts(draft: Draft) -> Draft:
    """Return the draft unchanged, or raise if any number lacks a fact."""
    extra = unsupported_numbers(draft.text, draft.facts)
    if extra:
        raise ContentError(f"unsupported number(s) in {draft.kind.value} draft: {extra[:3]}")
    return draft


def option_label(code: str | None, home: str, away: str) -> str:
    """Team name for an option code; used wherever an answer is shown."""
    if code is None:
        return "Skipped"
    return {Side.H.value: home, Side.A.value: away, NEITHER: "Neither"}[code]


def render_preview(story: Story, home: str, away: str) -> Draft:
    """The pregame line, or a neutral fixture line when there is no supported comparison."""
    text = story.text if story.facts else f"{home} against {away}. {story.text}"
    facts = tuple(
        Fact(
            id=f"{story.facts[0]}.{index}",
            text=number,
            unit="value",
            subject=story.facts[0],
            as_of=0,
            refs=story.facts,
        )
        for index, number in enumerate(story.numbers, start=1)
    )
    return validate_facts(Draft(DraftKind.PREVIEW, 0, text, facts))


def render_pick(pick: Pick, home: str, away: str) -> Draft:
    """A community question with its observation, labelled as a replay."""
    options = " / ".join(option_label(code, home, away) for code in pick.options)
    refs = tuple(f"#{seq}" for seq in (pick.trigger or (pick.opened,)))
    if pick.opened == 0:
        return validate_facts(
            Draft(DraftKind.PICK, 0, f"Replay pick, before tip. {pick.question} {options}.", ())
        )
    moment = f"{period_label(pick.period)} {clock_label(pick.left_ms)}"
    score = f"{pick.h}–{pick.a}"
    facts = [
        Fact("moment", moment, "clock", "game", pick.opened, (f"#{pick.opened}",)),
        Fact("score", score, "points", "game", pick.opened, (f"#{pick.opened}",)),
    ]
    reason = ""
    if not pick.reason.startswith("Scoring update"):
        reason = f" {pick.reason}."
        facts.extend(
            Fact(f"reason.{i}", match.group(0), "signal", "game", pick.opened, refs)
            for i, match in enumerate(_NUMBER.finditer(pick.reason), start=1)
        )
    text = f"Replay pick at {moment}: {home} {score} {away}.{reason} {pick.question} {options}."
    return validate_facts(Draft(DraftKind.PICK, pick.opened, text, tuple(facts)))


def render_recap(report: Report, home: str, away: str) -> Draft:
    """Two sentences at most: the result, then the longest run when it is worth a sentence."""
    winner = home if report.winner == Side.H else away
    high, low = max(report.h, report.a), min(report.h, report.a)
    score = f"{high}–{low}"
    facts = [
        Fact(
            "final",
            score,
            "points",
            winner,
            report.cursor,
            (f"#{report.period_end_seq}", f"#{report.final_seq}"),
        )
    ]
    ending = ""
    if report.overtimes == 1:
        ending = " in overtime"
    elif report.overtimes > 1:
        word = number_word(report.overtimes)
        ending = f" after {word} overtimes"
        facts.append(
            Fact("overtimes", word, "periods", "game", report.cursor, (f"#{report.final_seq}",))
        )
    text = f"{winner} finished ahead {score}{ending}."
    run = report.longest_run
    if run.points >= RECAP_RUN_MINIMUM:
        word = number_word(run.points)
        side = home if run.side == Side.H else away
        text += f" {side} scored {word} unanswered points."
        facts.append(
            Fact(
                "longest_run",
                word,
                "points",
                side,
                report.cursor,
                (f"#{run.from_seq}", f"#{run.to_seq}"),
            )
        )
    draft = Draft(DraftKind.RECAP, report.cursor, text, tuple(facts))
    if len(text) > CAPTION_LIMIT:
        raise ContentError("the recap is longer than a caption")
    return validate_facts(draft)


def render_return_question(as_of: int) -> Draft:
    return Draft(DraftKind.RETURN, as_of, RETURN_QUESTION, ())


def export_text(
    text: str, *, attribution: str, mode_label: str, edited: bool, facts: Sequence[Fact]
) -> str:
    """Plain UTF-8 text for a manual download. Credit is added outside the caption."""
    clean = "\n".join(
        "".join(ch for ch in line if ch.isprintable()).rstrip() for line in text.splitlines()
    ).strip()
    lines = [clean, "", "---", mode_label, attribution]
    if edited:
        lines.append("Edited copy: numbers were not re-verified by GameDay.")
    else:
        lines.extend(f"Fact {fact.id}: {fact.text} ({', '.join(fact.refs)})" for fact in facts)
    return "\n".join(lines) + "\n"
