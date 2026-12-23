"""GameDay dashboard entry point.

Run locally from the repository root:

    uv run --frozen --extra api streamlit run app.py --server.address 127.0.0.1

The public process reads only the preset bundle named by ``GAMEDAY_*`` settings. A private
snapshot can be opened only by ``python -m gameday.cli serve-local``, which passes a command
line argument that a visitor cannot supply, and only while the server listens on loopback.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import streamlit as st

from gameday.config import ConfigError, Settings
from gameday.service import Service
from gameday.store import SnapshotError, open_bundle, read_descriptor
from ui import components, developer, home, replay, report

LOCAL_FLAG = "--local-snapshot"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
NOTICE = (
    "GameDay is an independent demonstration. Historical replays use recorded events. Simulated "
    "examples are labeled. No affiliation with or endorsement by any league, team or platform is "
    "implied. Points have no financial value."
)


def local_snapshot(arguments: Sequence[str]) -> Path | None:
    """The private snapshot chosen on the command line, if any."""
    if LOCAL_FLAG not in arguments:
        return None
    position = arguments.index(LOCAL_FLAG) + 1
    if position >= len(arguments):
        raise SnapshotError("the local snapshot path is missing")
    return Path(arguments[position])


@st.cache_resource(show_spinner=False, max_entries=4)
def _open(path: str, sidecar: str, mode: str, channel: str, stamp: str) -> Service:
    """Verify a bundle once per file version and day. The result is immutable."""
    store, descriptor = open_bundle(
        Path(path), Path(sidecar), mode=mode, channel=channel, today=datetime.now(UTC).date()
    )
    return Service(store, descriptor)


def load_service() -> tuple[Service, bool]:
    """The verified service for this process and whether it is a private local view."""
    private = local_snapshot(sys.argv[1:])
    if private is not None:
        if st.get_option("server.address") not in LOOPBACK:
            raise SnapshotError("a private snapshot may be opened only on this computer")
        database, sidecar, mode, channel = (
            private, private.with_suffix(".json"), "historical", "local",
        )  # fmt: skip
    else:
        settings = Settings.from_env()
        database, sidecar = settings.bundle_db_path, settings.bundle_descriptor_path
        mode, channel = settings.mode.value, "display"
    today = datetime.now(UTC).date().isoformat()
    stamp = f"{read_descriptor(sidecar).db_sha256}:{today}"
    return _open(str(database), str(sidecar), mode, channel, stamp), private is not None


def _leave_replay(service: Service) -> None:
    """Changing view pauses a running replay at its exact play."""
    replay.handle_command(service, "pause")


def main() -> None:
    st.set_page_config(
        page_title="GameDay replay",
        page_icon="🏀",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    components.style()
    with st.container(key="gd-root"):
        try:
            service, private = load_service()
            featured = service.catalog(service.snapshot, 0, 1).items
        except (SnapshotError, ConfigError) as exc:
            st.title("GameDay", anchor=False)
            st.error(
                "The replay data could not be verified, so nothing is shown. Try again in a "
                f"minute. If it stays like this, the published build needs attention ({exc})."
            )
            return
        first = featured[0]
        label = components.mode_label(service.mode, first.league, first.season, private=private)
        st.html(
            '<div class="gd-head"><span class="gd-brand">GameDay</span>'
            f'<span class="gd-mode">{label}</span></div>'
        )
        view = st.segmented_control(
            "View",
            replay.VIEWS,
            default=None if "view" in st.session_state else replay.VIEWS[0],
            required=True,
            key="view",
            label_visibility="collapsed",
            on_change=_leave_replay,
            args=(service,),
        )
        if view == replay.REPLAY:
            replay.render(service)
        elif view == replay.REPORT:
            report.render_report(service, label)
        elif view == replay.DEVELOPER:
            developer.render_developer(service)
        else:
            home.render_home(service)
        st.divider()
        st.caption(f"{service.descriptor.attribution.rstrip('.')}. {NOTICE}")


main()
