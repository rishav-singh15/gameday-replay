"""Replay controls and the timed stage.

Invariants:
- ``st.session_state`` holds one immutable :class:`ReplaySession` per browser connection. A
  command computes a complete new value and commits it with one assignment, so an interrupted
  rerun never leaves half a step behind.
- Commands run as widget callbacks, before any timer logic in the same rerun. A command that
  no longer applies changes nothing and explains itself.
- One fragment owns everything that moves. It reruns every half second only while the replay
  is running; any change of mode reruns the page once to install or remove the timer.
- Nothing sleeps, loops or starts a thread, and no module-level value belongs to a visitor.
"""

from __future__ import annotations

import time

import streamlit as st

from gameday import replay
from gameday.content import option_label
from gameday.domain import Flag, Pick, PickStatus, PickType, period_label
from gameday.picks import PickError
from gameday.replay import Checkpoint, Mode, ReplayError, ReplaySession, Speed
from gameday.service import Service, ServiceError
from gameday.store import GameRow, SnapshotError
from ui import components

__all__ = [
    "VIEWS",
    "current_session",
    "go_to",
    "handle_command",
    "monotonic",
    "open_replay",
    "render",
    "render_fragment",
    "show_closed_notice",
]

HOME, REPLAY, REPORT, DEVELOPER = "Home", "Replay", "Report & Studio", "Developer"
VIEWS = (HOME, REPLAY, REPORT, DEVELOPER)
SPEED_HELP = "Plays per half second: Slow 1, Standard 5, Express 15."


def monotonic() -> float:
    """The clock behind timers and response times. Tests replace it."""
    return time.monotonic()


# --------------------------------------------------------------------------------------------
# Session state
# --------------------------------------------------------------------------------------------


def current_session(service: Service) -> ReplaySession | None:
    """This visitor's replay. Rebuilt from its checkpoint if the program was reloaded.

    A code reload leaves objects of old classes in the browser session. The checkpoint holds
    only plain values, so the replay can be folded again and verified instead of trusted.
    """
    stored = st.session_state.get("session")
    if isinstance(stored, ReplaySession):
        if stored.snapshot == service.snapshot:
            return stored
        _forget("The replay data was updated, so the previous replay was closed.")
        return None
    saved = st.session_state.get("checkpoint")
    if stored is None or saved is None:
        return None
    try:
        checkpoint = Checkpoint(*saved)
        events = service.prefix(checkpoint.game_id, checkpoint.snapshot, checkpoint.cursor)
        restored = replay.restore(checkpoint, events, monotonic())
    except (ReplayError, PickError, ServiceError, SnapshotError, TypeError, ValueError):
        _forget("The previous replay could not be restored. Start a fresh one.")
        return None
    _commit(restored)
    return restored


def _commit(session: ReplaySession) -> None:
    saved = replay.checkpoint(session)
    st.session_state["checkpoint"] = tuple(getattr(saved, name) for name in saved.__slots__)
    st.session_state["session"] = session


def _forget(message: str) -> None:
    st.session_state["session"] = None
    st.session_state["checkpoint"] = None
    st.session_state["notice"] = message


def show_closed_notice() -> None:
    """Say why the previous replay disappeared, on whichever view the visitor lands."""
    notice = st.session_state.get("notice")
    if notice:
        st.warning(notice)


def go_to(view: str) -> None:
    """Switch views from a callback."""
    st.session_state["view"] = view


# --------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------


def open_replay(
    service: Service, game_id: str, choice: str | None = None, *, paused: bool = False
) -> None:
    """Start a new replay of a game with a winner choice or an explicit skip."""
    epoch = int(st.session_state.get("epoch", 0)) + 1
    now = monotonic()
    speed = st.session_state.get("speed", Speed.STANDARD.value)
    session = replay.new_session(
        service.snapshot, game_id, epoch=epoch, speed=Speed(speed), now=now
    )
    session = replay.start(session, choice, now)
    if paused:
        session = replay.pause(session)
    st.session_state["epoch"] = epoch
    st.session_state["confirm"] = None
    st.session_state["notice"] = None
    _commit(session)
    go_to(REPLAY)


def handle_command(service: Service, name: str, **values: object) -> None:
    """Apply one control to the current session, or record why it could not be applied."""
    session = current_session(service)
    if session is None:
        return
    now = monotonic()
    st.session_state["notice"] = None
    try:
        if name == "pause":
            session = replay.pause(session)
        elif name == "resume":
            session = replay.resume(session, now)
        elif name == "step":
            session = replay.step(
                session,
                service.next_event,
                epoch=int(str(values["epoch"])),
                cursor=int(str(values["cursor"])),
                now=now,
            )
        elif name == "answer":
            code = None if values["code"] is None else str(values["code"])
            if session.mode == Mode.READY:
                session = replay.start(session, code, now)
            else:
                session = replay.answer(
                    session,
                    str(values["pick_id"]),
                    code,
                    epoch=int(str(values["epoch"])),
                    cursor=int(str(values["cursor"])),
                    now=now,
                )
        elif name == "speed":
            chosen = st.session_state.get(str(values["key"])) or session.speed.value
            st.session_state["speed"] = chosen
            session = replay.set_speed(session, Speed(chosen))
        elif name == "ask-restart":
            session = replay.pause(session)
            st.session_state["confirm"] = "restart"
        elif name == "cancel-restart":
            st.session_state["confirm"] = None
        elif name == "restart":
            session = replay.restart(session, now)
            st.session_state["epoch"] = session.epoch
            st.session_state["confirm"] = None
    except (ReplayError, PickError) as exc:
        st.session_state["notice"] = str(exc)
        return
    _commit(session)


def _tick(service: Service, session: ReplaySession) -> ReplaySession:
    """Advance if due. A storage failure stops the replay without inventing an outcome."""
    try:
        moved = service.tick(session, monotonic())
    except (ReplayError, ServiceError, SnapshotError):
        moved = replay.pause(session)
        st.session_state["notice"] = "The recording could not be read. Try Continue in a moment."
    if moved is not session:
        _commit(moved)
    return moved


# --------------------------------------------------------------------------------------------
# Stage
# --------------------------------------------------------------------------------------------


def render(service: Service) -> None:
    """The Replay view."""
    session = current_session(service)
    if session is None:
        st.subheader("No replay is open", anchor=False)
        show_closed_notice()
        st.write("Choose a matchup on Home to start one.")
        st.button("Go to Home", type="primary", key="replay-go-home", on_click=go_to, args=(HOME,))
        return
    render_fragment(service)


def render_fragment(service: Service) -> None:
    """Install the stage with a timer only while the replay is running."""
    session = current_session(service)
    running = session is not None and session.mode == Mode.RUNNING

    @st.fragment(run_every=replay.TICK_SECONDS if running else None)
    def stage() -> None:
        active = current_session(service)
        if active is None or st.session_state.get("view") != REPLAY:
            st.rerun()  # a callback in here closed the replay or changed the view
        if active.mode == Mode.RUNNING:
            active = _tick(service, active)
        if (active.mode == Mode.RUNNING) != running:
            st.rerun()  # the timer must be installed or removed by a full page run
        _draw(service, active)

    stage()


def _draw(service: Service, session: ReplaySession) -> None:
    projection = session.projection
    game = service.game(session.game_id, session.snapshot)
    home, away = game.home.name, game.away.name
    st.html(components.scoreboard_html(projection.state, game))
    notice = st.session_state.get("notice")
    if notice:
        st.warning(notice)
    _question(service, session, home, away)
    _controls(service, session)

    # Picks come first in reading order, so a phone shows the proof right under the controls.
    # On wider screens the stylesheet moves that column to the right of the chart.
    with st.container(key="gd-stage-columns"):
        side, main = st.columns([1, 2], gap="large")
    with main:
        st.subheader("Score margin", anchor=False)
        paused = session.mode != Mode.RUNNING
        components.render_margin_chart(projection, home, away, key="gd-margin", full=paused)
        if paused and projection.marks:
            with st.expander("Scores as a table", key=f"gd-table-{session.epoch}"):
                st.html(components.margin_table_html(projection.marks, home, away))
        st.subheader("Latest plays", anchor=False)
        st.html(components.feed_html(projection.state.recent, home, away, "Most recent play first"))
    with side:
        _picks_panel(service, session, game)
        _reason_panel(session, game)


def _question(service: Service, session: ReplaySession, home: str, away: str) -> None:
    """The one decision that stops the replay, directly under the score."""
    if session.mode == Mode.INVALID:
        st.error(
            f"This recording stopped being reliable, so the replay ended. "
            f"{session.projection.problem} Unresolved questions are void and worth nothing. "
            f"Build {session.snapshot}."
        )
        return
    if session.mode == Mode.DONE:
        with st.container(key="gd-done", horizontal=True, vertical_alignment="center"):
            st.button(
                "See the report",
                type="primary",
                key=f"gd-to-report-{session.epoch}",
                on_click=go_to,
                args=(REPORT,),
            )
            st.write("The game is over. The report uses the same plays you just watched.")
        return
    pick = session.open_question
    if pick is None:
        return
    with st.container(key="gd-question", border=True):
        st.write(_question_reason(session, pick, home, away))
        st.subheader(pick.question, anchor=False)
        st.caption(f"{pick.note} There is no timer: it waits until you answer or skip.")
        with st.container(horizontal=True, gap="small"):
            for code in pick.options:
                _answer_button(service, session, pick, code, option_label(code, home, away))
            _answer_button(service, session, pick, None, "Skip")


def _question_reason(session: ReplaySession, pick: Pick, home: str, away: str) -> str:
    """Why the question is being asked now, naming the team whose scoring raised it."""
    if pick.type == PickType.WIN:
        return "Before tip. The replay starts when you choose."
    if pick.reason_code in (Flag.LEAD_CHANGE, Flag.RUN, Flag.RECOVERY):
        team = home if session.projection.state.run > 0 else away
        return f"The replay is paused. {team}: {pick.reason[0].lower()}{pick.reason[1:]}."
    return f"The replay is paused. {pick.reason}."


def _answer_button(
    service: Service, session: ReplaySession, pick: Pick, code: str | None, label: str
) -> None:
    st.button(
        label,
        key=f"gd-answer-{session.epoch}-{pick.opened}-{code or 'skip'}",
        type="tertiary" if code is None else "secondary",
        on_click=handle_command,
        args=(service, "answer"),
        kwargs={
            "pick_id": pick.id,
            "code": code,
            "epoch": session.epoch,
            "cursor": session.cursor,
        },
    )


def _controls(service: Service, session: ReplaySession) -> None:
    epoch, waiting = session.epoch, session.open_question is not None
    over = session.mode in (Mode.DONE, Mode.INVALID)
    if st.session_state.get("confirm") == "restart":
        with st.container(key="gd-confirm", border=True):
            st.write("Go back to the opening tip? This clears your answers and points here.")
            with st.container(horizontal=True):
                st.button(
                    "Restart the replay",
                    type="primary",
                    key=f"gd-restart-yes-{epoch}",
                    on_click=handle_command,
                    args=(service, "restart"),
                )
                st.button(
                    "Keep this replay",
                    key=f"gd-restart-no-{epoch}",
                    on_click=handle_command,
                    args=(service, "cancel-restart"),
                )
        return
    with st.container(key="gd-controls", horizontal=True, vertical_alignment="bottom", gap="small"):
        if session.mode == Mode.RUNNING:
            st.button(
                "Pause",
                key=f"gd-pause-{epoch}",
                on_click=handle_command,
                args=(service, "pause"),
            )
        else:
            st.button(
                "Continue" if session.cursor else "Start",
                type="primary" if not (waiting or over) else "secondary",
                key=f"gd-resume-{epoch}",
                disabled=waiting or over,
                on_click=handle_command,
                args=(service, "resume"),
            )
        st.button(
            "Step one play",
            key=f"gd-step-{epoch}",
            disabled=session.mode != Mode.PAUSED,
            on_click=handle_command,
            args=(service, "step"),
            kwargs={"epoch": epoch, "cursor": session.cursor},
        )
        st.button(
            "Restart",
            key=f"gd-restart-{epoch}",
            on_click=handle_command,
            args=(service, "ask-restart"),
        )
        speed_key = f"gd-speed-{epoch}"
        st.segmented_control(
            "Speed",
            [speed.value for speed in Speed],
            default=session.speed.value,
            required=True,
            key=speed_key,
            help=SPEED_HELP,
            disabled=over,
            on_change=handle_command,
            args=(service, "speed"),
            kwargs={"key": speed_key},
        )


def _picks_panel(service: Service, session: ReplaySession, game: GameRow) -> None:
    """Every question so far with its status, and the proof once it is settled."""
    tally = session.tally
    st.subheader("Your picks", anchor=False)
    if tally.graded:
        st.write(f"{tally.points} points, {tally.correct} of {tally.graded} correct")
    else:
        st.write("No graded answers yet.")
    projection = session.projection
    home, away = game.home.name, game.away.name
    periods = [
        (mark.h - before_h, mark.a - before_a)
        for mark, (before_h, before_a) in zip(
            projection.periods,
            [(0, 0), *((p.h, p.a) for p in projection.periods)],
            strict=False,
        )
    ]
    for pick, resolution in reversed(
        list(zip(projection.picks, projection.resolutions, strict=True))
    ):
        if session.open_question is not None and pick.id == session.open_question.id:
            continue
        response = session.response(pick.id)
        name = (
            "Winner" if pick.type == PickType.WIN else f"Next points, {period_label(pick.period)}"
        )
        settled = resolution.status in (PickStatus.SETTLED, PickStatus.VOID)
        state = {
            PickStatus.SETTLED: option_label(resolution.answer, home, away),
            PickStatus.VOID: "void",
        }.get(resolution.status, "waiting")
        with st.expander(
            f"{name}: {state}",
            expanded=settled and pick.type == PickType.NEXT,
            key=f"gd-proof-{session.epoch}-{pick.opened}-{int(settled)}",
        ):
            events = ()
            if pick.type == PickType.NEXT and resolution.settled_cursor is not None:
                events = service.event_page(
                    session.game_id,
                    session.snapshot,
                    after=pick.opened - 1,
                    at=resolution.settled_cursor,
                    limit=100,
                ).items
            st.html(components.proof_html(pick, resolution, response, events, home, away, periods))


def _reason_panel(session: ReplaySession, game: GameRow) -> None:
    """Why the latest highlighted moment stood out."""
    st.subheader("What stood out", anchor=False)
    highlights = session.projection.highlights
    if not highlights:
        st.caption("Runs, lead changes and comebacks will be explained here as they happen.")
        return
    latest = highlights[-1]
    team = game.home.name if latest.run > 0 else game.away.name
    text = latest.explanation
    st.write(f"{team}: {text[0].lower()}{text[1:]} (play #{latest.seq}).")
    with st.expander(f"Excitement {latest.excitement} of 100, and why", key="gd-why"):
        st.html(components.signal_html(latest))
