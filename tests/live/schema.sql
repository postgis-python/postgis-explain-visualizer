-- Fixture schema for the live-server verification harness.
--
-- Four tables, deliberately paired: `parcels`/`sensors` carry a GiST index,
-- `parcels_noidx`/`sensors_noidx` are identical but unindexed. That pairing is
-- what lets a scenario provoke a sequential scan without touching planner GUCs:
-- the seq scan happens because no index exists, not because the cost model was
-- nudged into it.
--
-- Row counts are the smallest that still make the planner genuinely prefer a
-- GiST index over a sequential scan for the healthy scenarios. Loading is a
-- couple of seconds on any of the supported server versions.

CREATE EXTENSION IF NOT EXISTS postgis;

DROP TABLE IF EXISTS parcels, parcels_noidx, sensors, sensors_noidx;

-- 20 000 small square polygons on a 200x100 grid covering roughly 20x10 degrees.
CREATE TABLE parcels (
    id       integer PRIMARY KEY,
    kind     text NOT NULL,
    geom     geometry(Polygon, 4326) NOT NULL
);

INSERT INTO parcels (id, kind, geom)
SELECT
    g,
    CASE g % 4 WHEN 0 THEN 'residential'
               WHEN 1 THEN 'commercial'
               WHEN 2 THEN 'industrial'
               ELSE 'agricultural' END,
    ST_MakeEnvelope(
        -10.0 + (g % 200) * 0.1,
        40.0  + (g / 200) * 0.1,
        -10.0 + (g % 200) * 0.1 + 0.08,
        40.0  + (g / 200) * 0.1 + 0.08,
        4326
    )
FROM generate_series(0, 19999) AS g;

-- 20 000 points scattered over the same extent.
CREATE TABLE sensors (
    id       integer PRIMARY KEY,
    status   text NOT NULL,
    geom     geometry(Point, 4326) NOT NULL
);

INSERT INTO sensors (id, status, geom)
SELECT
    g,
    CASE g % 3 WHEN 0 THEN 'online' WHEN 1 THEN 'offline' ELSE 'unknown' END,
    ST_SetSRID(
        ST_MakePoint(
            -10.0 + (g % 200) * 0.1 + 0.04,
            40.0  + (g / 200) * 0.1 + 0.04
        ),
        4326
    )
FROM generate_series(0, 19999) AS g;

-- The unindexed twins. Same rows, same statistics, no GiST index.
CREATE TABLE parcels_noidx AS TABLE parcels;
CREATE TABLE sensors_noidx AS TABLE sensors;

CREATE INDEX parcels_geom_idx ON parcels USING GIST (geom);
CREATE INDEX sensors_geom_idx ON sensors USING GIST (geom);

ANALYZE parcels;
ANALYZE sensors;
ANALYZE parcels_noidx;
ANALYZE sensors_noidx;
