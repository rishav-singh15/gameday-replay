"""Reproduce a displayed fact: the same dictionaries the HTTP API returns, at this cursor.

Invariants:
- The JSON is built in this process by the shared service. The page works without the API.
- It shows the current cursor only and offers no way to advance the replay.
"""

from __future__ import annotations

import json
from html import escape

import streamlit as st

from gameday import __version__
from gameday.domain import RULES_VERSION, SCHEMA_VERSION, TEMPLATE_VERSION, Phase
from gameday.replay import ReplaySession
from gameday.service import Document, Service
from ui.replay import current_session

__all__ = ["render_developer"]

BASE = "http://127.0.0.1:8000"
START_API = (
    "uv run --frozen --extra api python -m uvicorn api.main:app --host 127.0.0.1 --port 8000"
)
CALCULATION = """
- **Order.** Plays are applied by sequence number. Clocks can repeat, so time never decides order.
- **Excitement.** 35 closeness + 25 run + 20 lead change + 15 time played + 5 recent scores,
  rounded once. It is an editorial weighting, not a probability.
- **Next points.** Opens on the first run, lead change, comeback or excitement crossing with at
  least 90 seconds left in the period; otherwise on the first score from 6:00 in Q1. The first
  later points in the period decide it. If the period ends first, the answer is Neither.
- **Winner.** Decided only by a verified final, overtime included.
"""


def render_developer(service: Service) -> None:
    session = current_session(service)
    st.subheader("Reproduce this decision", anchor=False)
    st.write(
        "The dashboard and the HTTP API share one implementation. These are the exact documents "
        "for the play you are looking at."
    )
    facts = (
        ("Snapshot", service.snapshot, f"schema {SCHEMA_VERSION}"),
        ("Rules", RULES_VERSION, f"templates {TEMPLATE_VERSION}"),
        ("Program", __version__, "probability model: rules only"),
    )
    cells = "".join(
        f"<div><dt>{name}</dt><dd>{escape(value)}<small>{note}</small></dd></div>"
        for name, value, note in facts
    )
    st.html(f'<dl class="gd-pair">{cells}</dl>')
    if session is None:
        game_id, cursor = service.catalog(service.snapshot, 0, 1).items[0].id, 0
        st.caption("No replay is open, so this shows the featured game before tip.")
    else:
        game_id, cursor = session.game_id, session.cursor
    choices = _documents(service, session, game_id, cursor)
    name = st.segmented_control(
        "Document", list(choices), default="Questions", required=True, key="gd-document"
    )
    path, document = choices[name or "Questions"]
    st.code(f'curl -fsS "{BASE}{path}"', language=None)
    st.code(json.dumps(document, indent=2, ensure_ascii=False), language="json", height=360)
    st.caption(
        "To run the API next to this page, use the command below in a second terminal, then open "
        f"{BASE}/docs."
    )
    st.code(START_API, language=None)
    st.subheader("How the numbers are made", anchor=False)
    st.markdown(CALCULATION)
    st.subheader("Limits", anchor=False)
    st.markdown(
        "- A recorded sequence is replayed. It cannot show when a play first reached viewers.\n"
        "- Anyone can look up a historical result, so points here are only for fun.\n"
        "- An offline study did not justify a win probability, so none is shown. Runs describe a "
        "game; they did not predict its winner."
    )
    st.caption(f"Data credit: {service.descriptor.attribution}")


def _documents(
    service: Service, session: ReplaySession | None, game_id: str, cursor: int
) -> dict[str, tuple[str, Document]]:
    version = service.snapshot
    root = f"/v1/games/{game_id}"
    after = max(0, cursor - 5)
    documents = {
        "Questions": (
            f"{root}/picks?v={version}&at={cursor}",
            service.picks_document(game_id, version, cursor),
        ),
        "State": (
            f"{root}/state?v={version}&at={cursor}",
            service.state_document(game_id, version, cursor),
        ),
        "Plays": (
            f"{root}/events?v={version}&at={cursor}&after={after}",
            service.events_document(game_id, version, at=cursor, after=after),
        ),
        "Preview": (f"{root}/preview?v={version}", service.preview_document(game_id, version)),
        "Health": ("/v1/health", service.health_document()),
    }
    if session is not None and session.projection.state.phase == Phase.FINAL:
        documents["Report"] = (
            f"{root}/report?v={version}&at={cursor}",
            service.report_document(game_id, version, cursor),
        )
    return documents
