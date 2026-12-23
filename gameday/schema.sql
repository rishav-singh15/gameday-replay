-- GameDay runtime snapshot, schema version 1. One build per database file.
-- STRICT tables reject values of the wrong type. No outcome, event total or overtime flag is
-- stored in the catalog: the only way to learn a result is to read events in order.

CREATE TABLE build_info (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    snapshot     TEXT NOT NULL UNIQUE CHECK (length(snapshot) BETWEEN 1 AND 64),
    schema_v     INTEGER NOT NULL CHECK (schema_v = 1),
    provider     TEXT NOT NULL CHECK (provider IN ('espn', 'stats', 'synthetic')),
    rules_v      TEXT NOT NULL,
    attribution  TEXT NOT NULL CHECK (length(attribution) > 0),
    display_mode TEXT NOT NULL CHECK (display_mode IN ('historical', 'synthetic'))
) STRICT;

CREATE TABLE team (
    id    TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 64),
    name  TEXT NOT NULL CHECK (length(name) > 0),
    short TEXT NOT NULL CHECK (length(short) BETWEEN 2 AND 12)
) STRICT;

CREATE TABLE game (
    id      TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 64),
    league  TEXT NOT NULL,
    season  INTEGER NOT NULL CHECK (season BETWEEN 1990 AND 2100),
    tip_utc TEXT NOT NULL CHECK (tip_utc GLOB '????-??-??T??:??:??Z'),
    home    TEXT NOT NULL REFERENCES team (id),
    away    TEXT NOT NULL REFERENCES team (id),
    neutral INTEGER NOT NULL CHECK (neutral IN (0, 1)),
    CHECK (home <> away)
) STRICT;

CREATE INDEX game_by_tip ON game (season, tip_utc, id);
CREATE INDEX game_by_home ON game (home, tip_utc);
CREATE INDEX game_by_away ON game (away, tip_utc);

CREATE TABLE event (
    game_id      TEXT NOT NULL REFERENCES game (id),
    seq          INTEGER NOT NULL CHECK (seq >= 1),
    source_key   TEXT NOT NULL,
    period       INTEGER NOT NULL CHECK (period >= 1),
    left_ms      INTEGER NOT NULL CHECK (left_ms >= 0),
    kind         TEXT NOT NULL CHECK (kind IN (
        'SCORE', 'MISS', 'REBOUND', 'TURNOVER', 'FOUL', 'SUB', 'TIMEOUT', 'OTHER',
        'END_PERIOD', 'FINAL')),
    side         TEXT CHECK (side IN ('H', 'A')),
    points       INTEGER NOT NULL CHECK (points BETWEEN 0 AND 3),
    player       TEXT,
    observed_utc TEXT,
    PRIMARY KEY (game_id, seq),
    UNIQUE (game_id, source_key),
    CHECK ((points > 0) = (kind = 'SCORE')),
    CHECK (points = 0 OR side IS NOT NULL),
    CHECK (kind NOT IN ('END_PERIOD', 'FINAL') OR left_ms = 0)
) STRICT;

CREATE INDEX event_by_period ON event (game_id, period, seq);

CREATE TABLE preview (
    game_id       TEXT PRIMARY KEY REFERENCES game (id),
    cutoff_utc    TEXT NOT NULL,
    features_json TEXT NOT NULL CHECK (json_valid(features_json)),
    history_json  TEXT NOT NULL CHECK (json_valid(history_json))
) STRICT;
