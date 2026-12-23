"""Find a matchup: one featured game, its supported comparison, and a short list.

Invariants:
- Everything here was known before tip. No score, winner, game length or highlight appears.
- Each comparison states how many games it rests on. Without support the text says so.
- Starting a new replay never silently throws away one that is in progress.
"""

from __future__ import annotations

from datetime import date
from html import escape

import streamlit as st

from gameday.preview import Form, Pair, one_decimal
from gameday.replay import Mode
from gameday.service import MAX_GAME_PAGE, PreviewView, Service
from gameday.store import GameRow
from ui import components
from ui.replay import REPLAY, current_session, go_to, open_replay, show_closed_notice

__all__ = ["render_home"]

ALL_TEAMS = "All teams"
LISTED = 8


def render_home(service: Service) -> None:
    games = _all_games(service)
    if not games:
        st.subheader("No games are available")
        st.write("This build has no approved games. Nothing is wrong with your browser.")
        return
    st.title("Replay the game. Make a pick. See the proof.", anchor=False)
    _in_progress(service)
    if st.session_state.get("preview") not in {game.id for game in games}:
        st.session_state["preview"] = None
    featured = games[0]
    _featured(service, featured)
    _more(service, games)


def _in_progress(service: Service) -> None:
    session = current_session(service)
    if session is None:
        show_closed_notice()
        return
    if session.mode in (Mode.DONE, Mode.INVALID):
        return
    game = service.game(session.game_id, session.snapshot)
    with st.container(key="gd-in-progress", horizontal=True, vertical_alignment="center"):
        st.write(f"{game.home.name} against {game.away.name} is paused where you left it.")
        st.button("Return to the replay", key="gd-return", on_click=go_to, args=(REPLAY,))


def _request(
    service: Service, game_id: str, choice: str | None, paused_key: str | None = None
) -> None:
    """Start now, or ask first when a replay would be lost.

    The checkbox is read here, not when the button was drawn, so a quick tick and click counts.
    """
    paused = paused_key is not None and bool(st.session_state.get(paused_key))
    session = current_session(service)
    if session is not None and session.cursor and session.mode not in (Mode.DONE, Mode.INVALID):
        st.session_state["confirm-open"] = (game_id, choice, paused)
        return
    open_replay(service, game_id, choice, paused=paused)


def _confirm(service: Service) -> bool:
    """Resolve a pending request to replace the current replay. True while asking."""
    wanted = st.session_state.get("confirm-open")
    if wanted is None:
        return False
    game_id, choice, paused = wanted

    def replace_it() -> None:
        st.session_state["confirm-open"] = None
        open_replay(service, game_id, choice, paused=paused)

    def keep_it() -> None:
        st.session_state["confirm-open"] = None
        go_to(REPLAY)

    with st.container(key="gd-confirm-open", border=True):
        st.write("Starting a new replay closes the one in progress, with its answers and points.")
        with st.container(horizontal=True):
            st.button(
                "Start the new replay", type="primary", key="gd-open-yes", on_click=replace_it
            )
            st.button("Return to my replay", key="gd-open-no", on_click=keep_it)
    return True


def _featured(service: Service, game: GameRow) -> None:
    view = service.get_preview(game.id, service.snapshot)
    home, away = game.home.name, game.away.name
    with st.container(key="gd-featured", border=True):
        left, right = st.columns([5, 4], gap="large", vertical_alignment="center")
        with left:
            st.html(
                f'<p class="gd-match"><span>{escape(home)}</span><span class="gd-v">v</span>'
                f"<span>{escape(away)}</span></p>"
                f'<p class="gd-when">{escape(components.tip_text(game.tip_utc))}</p>'
            )
            st.write(view.story.text)
            asking = _confirm(service)
            if not asking:
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.button(
                        "Replay a Featured Game",
                        type="primary",
                        key="gd-featured-start",
                        on_click=_request,
                        args=(service, game.id, None),
                    )
                    _preview_button(game.id, "Preview and pick")
                st.caption("Starts without a winner pick.")
        with right:
            st.html(components.form_guide_html(view.preview, home, away))
        if st.session_state.get("preview") == game.id and not asking:
            _preview(service, view)


def _preview_button(game_id: str, label: str) -> None:
    opened = st.session_state.get("preview") == game_id

    def toggle() -> None:
        st.session_state["preview"] = None if opened else game_id

    st.button("Close preview" if opened else label, key=f"gd-preview-{game_id}", on_click=toggle)


def _all_games(service: Service) -> tuple[GameRow, ...]:
    """The whole approved catalog in pregame order, read page by page."""
    games: list[GameRow] = []
    offset: int | None = 0
    while offset is not None:
        page = service.catalog(service.snapshot, offset, MAX_GAME_PAGE)
        games.extend(page.items)
        offset = page.next_offset
    return tuple(games)


def _more(service: Service, games: tuple[GameRow, ...]) -> None:
    others = games[1:]
    if not others:
        return
    st.subheader("More matchups", anchor=False)
    teams = sorted({name for game in others for name in (game.home.name, game.away.name)})
    chosen = ALL_TEAMS
    if len(teams) > 2:
        chosen = st.selectbox("Team", [ALL_TEAMS, *teams], key="gd-team")
    matching = [g for g in others if chosen in (ALL_TEAMS, g.home.name, g.away.name)]
    if len(matching) > LISTED:
        st.caption(f"Showing the {LISTED} most evenly matched of {len(matching)}, before tip.")
    for game in matching[:LISTED]:
        view = service.get_preview(game.id, service.snapshot)
        with st.container(key=f"gd-game-{game.id}", border=True):
            st.markdown(f"**{_plain(game.home.name)} v {_plain(game.away.name)}**")
            st.caption(components.tip_text(game.tip_utc))
            st.write(view.story.text)
            with st.container(horizontal=True):
                st.button(
                    "Replay this game",
                    key=f"gd-start-{game.id}",
                    on_click=_request,
                    args=(service, game.id, None),
                )
                _preview_button(game.id, "Preview and pick")
            if st.session_state.get("preview") == game.id:
                _preview(service, view)


def _plain(text: str) -> str:
    """Escape Markdown control characters in a name."""
    return "".join(f"\\{ch}" if ch in "\\`*_{}[]()#+-.!|<>~$:" else ch for ch in text)


# --------------------------------------------------------------------------------------------
# Preview
# --------------------------------------------------------------------------------------------


def _day(iso: str | None) -> str:
    if iso is None:
        return "–"
    value = date.fromisoformat(iso)
    return f"{value.day} {value:%B}"


def _form_rows(home: Form, away: Form) -> str:
    def average(form: Form, total: int) -> str:
        return f"{one_decimal(total, form.n):.1f}" if form.supported else "needs 3 games"

    def streak(form: Form) -> str:
        if form.streak is None or abs(form.streak) < 3:
            return "–"
        return f"{abs(form.streak)} {'wins' if form.streak > 0 else 'losses'}"

    def dates(form: Form) -> str:
        return f"{_day(form.first)} to {_day(form.last)}" if form.n else "–"

    measures = (
        ("Earlier games counted", lambda f: str(f.n)),
        ("Dates", dates),
        ("Won and lost", lambda f: f"{f.wins}–{f.losses}"),
        ("Points per game", lambda f: average(f, f.points_for)),
        ("Allowed per game", lambda f: average(f, f.points_against)),
        ("Current streak", streak),
    )
    return "".join(
        f'<tr><td>{label}</td><td class="gd-num">{escape(measure(home))}</td>'
        f'<td class="gd-num">{escape(measure(away))}</td></tr>'
        for label, measure in measures
    )


def _pair_text(pair: Pair | None, home: str, away: str) -> str:
    if pair is None:
        return "No earlier meeting this season is on record."
    winner = home if pair.latest_winner == "H" else away
    games = "meeting" if pair.n == 1 else "meetings"
    dates = ", ".join(_day(value) for value in pair.dates)
    return (
        f"{pair.n} earlier {games} this season ({dates}): {home} won {pair.home_side_wins}. "
        f"{pair.close} decided by 5 points or fewer. {winner} won the latest by "
        f"{pair.latest_margin}."
    )


def _preview(service: Service, view: PreviewView) -> None:
    """Dated form, earlier meetings, and the optional winner question."""
    game, preview = view.game, view.preview
    home, away = game.home.name, game.away.name
    st.html(
        '<table class="gd-table gd-narrow">'
        "<caption>Form before tip, from completed games this season</caption>"
        '<thead><tr><th scope="col">Before tip</th>'
        f'<th scope="col" class="gd-num">{escape(home)}</th>'
        f'<th scope="col" class="gd-num">{escape(away)}</th></tr></thead>'
        f"<tbody>{_form_rows(preview.home, preview.away)}</tbody></table>"
    )
    st.write(_pair_text(preview.pair, home, away))
    omitted = preview.home.omitted + preview.away.omitted
    note = "Only games finished well before tip are counted."
    if omitted:
        subject = "1 earlier game is" if omitted == 1 else f"{omitted} earlier games are"
        note += f" {subject} left out because the result was not certainly known in time."
    st.caption(note)
    st.subheader("Who wins, including overtime?", anchor=False)
    st.caption("Optional and worth 10 points. No odds, nothing at stake. It locks when you start.")
    paused_key = f"gd-paused-{game.id}"
    st.checkbox("Start paused and step through the plays", key=paused_key)
    with st.container(horizontal=True):
        for code, name in (("H", home), ("A", away), (None, None)):
            st.button(
                f"Start with {name}" if name else "Start without a pick",
                type="secondary" if name else "tertiary",
                key=f"gd-win-{game.id}-{code or 'skip'}",
                on_click=_request,
                args=(service, game.id, code, paused_key),
            )
