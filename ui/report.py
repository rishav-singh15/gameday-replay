"""Understand the finished game and reuse a checked line of copy.

Invariants:
- Nothing about the result renders before the replay reaches a verified final.
- Drafts come from the shared templates. Editing one clears its review tick and marks the copy
  as edited; the original stays visible and can be restored.
- Export is a plain-text download that the visitor starts. Nothing is published or sent.
"""

from __future__ import annotations

from html import escape

import streamlit as st

from gameday import content
from gameday.content import Draft, option_label
from gameday.domain import Phase, PickStatus, PickType, Side, clock_label, period_label
from gameday.replay import ReplaySession, ScoreMark
from gameday.reports import Report
from gameday.service import Service
from gameday.store import GameRow
from ui import components
from ui.replay import HOME, REPLAY, current_session, go_to

__all__ = ["render_report"]

KINDS = ("Recap", "Community pick", "Pregame line", "Return question")


def render_report(service: Service, mode_text: str) -> None:
    session = current_session(service)
    if session is None or session.projection.state.phase != Phase.FINAL:
        st.subheader("The report opens at the final buzzer", anchor=False)
        st.write(
            "It is built from the plays you have watched, so it stays closed until the replay "
            "reaches a verified final."
        )
        target = (REPLAY, "Return to the replay") if session is not None else (HOME, "Go to Home")
        st.button(target[1], type="primary", key="gd-report-back", on_click=go_to, args=target[:1])
        return
    game = service.game(session.game_id, session.snapshot)
    view = service.report(session.projection)
    _summary(session, view.report, game)
    left, right = st.columns([3, 2], gap="large")
    with left:
        _highlights(session, view.report, game)
    with right:
        _ledger(session, game)
    _margin(session, game)
    _studio(service, session, game, view.recap, mode_text)


def _summary(session: ReplaySession, report: Report, game: GameRow) -> None:
    home, away = game.home.name, game.away.name
    st.html(components.scoreboard_html(session.projection.state, game))
    labels = [period_label(i) for i in range(1, len(report.periods) + 1)]
    head = "".join(f'<th scope="col" class="gd-num">{label}</th>' for label in labels)

    def line(name: str, index: int, total: int) -> str:
        cells = "".join(f'<td class="gd-num">{period[index]}</td>' for period in report.periods)
        return f'<tr><td>{escape(name)}</td>{cells}<td class="gd-num gd-strong">{total}</td></tr>'

    st.html(
        '<table class="gd-table"><caption>Score by period</caption><thead><tr>'
        f'<th scope="col">Team</th>{head}<th scope="col" class="gd-num">Final</th></tr></thead>'
        f"<tbody>{line(home, 0, report.h)}{line(away, 1, report.a)}</tbody></table>"
    )
    run = report.longest_run
    side = home if run.side == Side.H else away
    facts = [
        ("Longest run", f"{run.points} points", f"{side}, plays #{run.from_seq} to #{run.to_seq}"),
        ("Lead changes", str(report.changes), f"tied {_times(report.ties)} after tip"),
    ]
    if report.comeback:
        winner = home if report.winner == Side.H else away
        facts.append(("Comeback", f"{report.comeback} points", f"deepest deficit for {winner}"))
    if report.last_tied is not None:
        tied = report.last_tied
        facts.append(
            (
                "Last tied",
                f"{tied.h}–{tied.a}",
                f"{period_label(tied.period)} {clock_label(tied.left_ms)}, play #{tied.seq}",
            )
        )
    st.html(
        '<dl class="gd-pair">'
        + "".join(
            f"<div><dt>{escape(name)}</dt><dd>{escape(value)}<small>{escape(note)}</small></dd></div>"
            for name, value, note in facts
        )
        + "</dl>"
    )


def _highlights(session: ReplaySession, report: Report, game: GameRow) -> None:
    home, away = game.home.name, game.away.name
    st.subheader("Three moments to replay", anchor=False)
    st.caption(
        "Chosen after the final by the same excitement score, at least a minute of play apart. "
        "They describe the scoring; they do not claim what caused the result."
    )
    items = "".join(
        f'<li><span class="gd-at">{period_label(m.period)} {clock_label(m.left_ms)}</span>'
        f'<div><span class="gd-strong">{escape(m.reason)}</span>'
        f"<small>{escape(home if m.side == Side.H else away)} scored {m.points} in play "
        f"#{m.seq}</small></div>"
        f'<div class="gd-swing">{_before(m, 0)}–{_before(m, 1)} to {m.h}–{m.a} '
        f"<small>excitement {m.excitement}</small></div></li>"
        for m in report.highlights
    )
    st.html(f'<ol class="gd-moments">{items}</ol>')
    st.caption(
        f"Busiest period by average excitement: {period_label(report.active.period)}, "
        f"{report.active.mean:.0f} over {report.active.rows} scoring plays."
    )


def _margin(session: ReplaySession, game: GameRow) -> None:
    home, away = game.home.name, game.away.name
    st.subheader("Score margin", anchor=False)
    components.render_margin_chart(
        session.projection, home, away, key="gd-report-margin", full=True
    )
    with st.expander("Scores as a table"):
        st.html(components.margin_table_html(session.projection.marks, home, away))


def _times(count: int) -> str:
    return "once" if count == 1 else "twice" if count == 2 else f"{count} times"


def _before(mark: ScoreMark, index: int) -> int:
    """The score just before this basket."""
    scored = mark.points if (mark.side == Side.H) == (index == 0) else 0
    return (mark.h if index == 0 else mark.a) - scored


def _ledger(session: ReplaySession, game: GameRow) -> None:
    home, away = game.home.name, game.away.name
    tally = session.tally
    st.subheader("Your picks", anchor=False)
    st.html(
        f'<dl class="gd-pair"><div><dt>Points</dt><dd>{tally.points}<small>'
        + (f"{tally.correct} of {tally.graded} graded" if tally.graded else "No graded answers")
        + f"</small></dd></div><div><dt>Skipped</dt><dd>{tally.skipped}<small>"
        f"{tally.void} void</small></dd></div></dl>"
    )
    rows = []
    for pick, resolution in zip(
        session.projection.picks, session.projection.resolutions, strict=True
    ):
        response = session.response(pick.id)
        name = "Winner" if pick.type == PickType.WIN else "Next points"
        yours = option_label(response.code if response is not None else None, home, away)
        result = (
            option_label(resolution.answer, home, away)
            if resolution.status == PickStatus.SETTLED
            else "Void"
        )
        rows.append(
            f"<tr><td>{name}</td><td>{escape(yours)}</td><td>{escape(result)}</td>"
            f'<td class="gd-num">#{resolution.settled_cursor or "–"}</td></tr>'
        )
    st.html(
        '<table class="gd-table"><thead><tr><th scope="col">Question</th><th scope="col">You</th>'
        '<th scope="col">Result</th><th scope="col" class="gd-num">Settled by</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
    st.write(f"**{content.RETURN_QUESTION}**")
    st.button("Find another matchup", key="gd-another", on_click=go_to, args=(HOME,))


# --------------------------------------------------------------------------------------------
# Studio
# --------------------------------------------------------------------------------------------


def _drafts(
    service: Service, session: ReplaySession, game: GameRow, recap: Draft
) -> dict[str, Draft]:
    home, away = game.home.name, game.away.name
    preview = service.get_preview(game.id, session.snapshot)
    asked = session.projection.picks[-1]
    return {
        "Recap": recap,
        "Community pick": content.render_pick(asked, home, away),
        "Pregame line": content.render_preview(preview.story, home, away),
        "Return question": content.render_return_question(session.cursor),
    }


def _studio(
    service: Service, session: ReplaySession, game: GameRow, recap: Draft, mode_text: str
) -> None:
    st.subheader("Studio", anchor=False)
    st.caption("Draft lines from the facts above. Check, edit, then copy. Nothing is sent.")
    drafts = _drafts(service, session, game, recap)
    epoch = session.epoch
    kind = st.segmented_control(
        "Draft", KINDS, default=KINDS[0], required=True, key=f"gd-kind-{epoch}"
    )
    draft = drafts[kind or KINDS[0]]
    slot = f"{epoch}-{draft.kind.value}"
    text_key, review_key = f"gd-text-{slot}", f"gd-review-{slot}"
    if text_key not in st.session_state:
        st.session_state[text_key] = draft.text

    def unreview() -> None:
        st.session_state[review_key] = False

    def restore() -> None:
        st.session_state[text_key] = draft.text
        st.session_state[review_key] = False

    left, right = st.columns([3, 2], gap="large")
    with left:
        text = st.text_area(
            "Your copy", key=text_key, height=120, max_chars=600, on_change=unreview
        )
        edited = text != draft.text
        if edited:
            extra = content.unsupported_numbers(text, draft.facts)
            detail = f" Not in this game's facts: {', '.join(extra)}." if extra else ""
            st.warning(f"Edited copy · verify changes.{detail}")
        else:
            st.caption(f"Original draft, {len(text)} characters. Every number has a source.")
        reviewed = st.checkbox("I have checked this copy", key=review_key)
        with st.container(horizontal=True):
            st.download_button(
                "Download as text",
                data=content.export_text(
                    text,
                    attribution=service.descriptor.attribution,
                    mode_label=mode_text,
                    edited=edited,
                    facts=draft.facts,
                ),
                file_name=f"gameday-{draft.kind.value}.txt",
                mime="text/plain",
                key=f"gd-download-{slot}",
                type="primary",
                disabled=not reviewed or "text_export" not in service.descriptor.allowed_channels,
                on_click="ignore",
            )
            st.button(
                "Restore original", key=f"gd-restore-{slot}", disabled=not edited, on_click=restore
            )
    with right:
        _sources(draft)


def _sources(draft: Draft) -> None:
    st.write("**Original**")
    st.text(draft.text)
    if not draft.facts:
        st.caption("This line contains no numbers to check.")
        return
    rows = "".join(
        f'<tr><td class="gd-strong">{escape(fact.text)}</td><td>{escape(fact.unit)}</td>'
        f'<td class="gd-key">{escape(", ".join(fact.refs))}</td></tr>'
        for fact in draft.facts
    )
    st.html(
        '<table class="gd-table"><caption>Where each number comes from</caption><thead><tr>'
        '<th scope="col">In the text</th><th scope="col">Kind</th><th scope="col">Source</th>'
        f"</tr></thead><tbody>{rows}</tbody></table>"
    )
