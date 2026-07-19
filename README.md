# postgis-explain-visualizer

Read a PostgreSQL `EXPLAIN` plan for a spatial query and get back an annotated tree plus a
prioritised list of PostGIS-specific problems, each with the evidence from the plan and a concrete
fix — usually the exact `CREATE INDEX` statement.

## What it does

Feed it a plan, from a file or on stdin:

```
python -m spatial_explain examples/missing_gist_index.json
```

It will:

- parse `EXPLAIN (FORMAT JSON)` output (the primary, robust path) or plain-text
  `EXPLAIN (ANALYZE, BUFFERS)` output, into one normalized node tree;
- run ten spatial diagnostics over every node in that tree;
- print an indented plan with per-node timing bars, actual-vs-estimated rows, buffer counts and
  inline markers showing which nodes triggered which findings;
- print each finding with an explanation, the numbers it was derived from, and the fix;
- optionally emit JSON (for CI) or Markdown (for a pull request), and set a non-zero exit code when
  something at or above a chosen severity is found.

It never connects to a database. It reads text you already have.

### The diagnostics

```
$ python -m spatial_explain --list-rules
missing-gist-index  (critical)  Sequential scan with a spatial predicate: no usable GiST index
st-distance-not-sargable  (critical)  ST_Distance comparison used instead of ST_DWithin
knn-without-index  (warning)  KNN ordering resolved by a sort instead of an index scan
loose-bbox-prefilter  (warning)  Bitmap heap scan discards most of what the index returned
missing-bbox-operator  (warning)  Exact spatial predicate with no bounding-box prefilter
spatial-nested-loop  (warning)  Spatial join executed as a nested loop over a large outer side
spatial-row-misestimate  (warning)  Row estimate on a spatial node is far from reality
transform-defeats-index  (warning)  Geometry-transforming function wraps the indexed column
cold-cache-reads  (info)  Node reads most of its blocks from disk rather than cache
function-filter-on-geometry  (info)  Residual function filter on geometry could be indexed
```

## Why it exists

A generic plan visualiser tells you a node was slow. For spatial queries that is rarely the useful
part — the slow node is almost always a sequential scan or a nested loop, and the interesting
question is *why the GiST index was not usable*. The answers are a short, well-known list:

- there is no index on the geometry column;
- there is one, but the predicate wraps the column in `ST_Transform` so the stored bounding boxes no
  longer describe what is being compared;
- the predicate is `ST_Distance(a, b) < x`, which is a function result rather than an operator and
  therefore cannot be an index condition at all;
- `ORDER BY geom <-> point` was resolved by sorting the whole table instead of walking the index in
  distance order;
- the index *is* being used, but the bounding boxes are far larger than the geometries — a few
  county-sized multipolygons — so the box test passes tens of thousands of rows to an exact
  predicate that rejects nearly all of them.

Each of those has a different fix and they look nearly identical in a generic plan viewer. This tool
encodes the list, matches it against the plan, and shows the numbers that justify the conclusion so
you can disagree with it.

## Install

No packaging, no PyPI. Clone and run it from the repo root.

```
git clone <repository-url> postgis-explain-visualizer
cd postgis-explain-visualizer
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python -m spatial_explain --help
```

Python 3.10 or newer. The only runtime dependency is [rich](https://github.com/Textualize/rich),
used for terminal rendering; parsing and analysis are dependency-free.

## Usage

Capture a plan with as much instrumentation as you can afford:

```sql
EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
SELECT b.id FROM buildings b
WHERE ST_Intersects(b.geom, ST_MakeEnvelope(-73.99, 40.74, -73.98, 40.75, 4326));
```

Then pipe it in, or save it and pass the path.

### A clean plan

```
$ python -m spatial_explain examples/healthy_dwithin.json
EXPLAIN plan  format=json  nodes=3  planning=0.196ms  execution=3.968ms
  0 critical  0 warning  0 info

plan                                              time                  rows (est)  buffers hit/read
Aggregate                                       0.17ms  █░░░░░░░░░░░░░       1 (1)             141/0
  -> Bitmap Heap Scan on parcels p              3.46ms  ██████████████   874 (903)             141/0
     Filter: st_dwithin(p.geom, '010100002011…
     Recheck Cond: (p.geom && st_expand('0101…
    -> Bitmap Index Scan using parcels_geom_i…  0.28ms  █░░░░░░░░░░░░░   935 (903)              13/0
       Index Cond: (p.geom && st_expand('0101…

╭──────────────────────────────────────────── findings ────────────────────────────────────────────╮
│ No spatial issues detected in this plan.                                                         │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
```

This is what a healthy `ST_DWithin` looks like: the index answers a bounding-box test, the heap scan
rechecks the exact predicate, and the recheck throws away 61 of 935 candidates. Nothing to report.

### A missing GiST index

```
$ python -m spatial_explain examples/missing_gist_index.json
EXPLAIN plan  format=json  nodes=2  planning=0.311ms  execution=8423.104ms
  1 critical  1 warning  0 info

plan                                           time                     rows (est)  buffers hit/read
Gather                                      14.40ms  █░░░░░░░░░░░░░  1,207 (1,184)      1,284/98,341
  -> Seq Scan on buildings b              8408.11ms  ██████████████  1,206 (1,479)      1,284/98,341
     Filter: st_intersects(b.geom, '010…
     [x] missing-gist-index - Sequentia…
     [!] cold-cache-reads - Node reads …

───────────────────────────────────────────── findings ─────────────────────────────────────────────
╭─ 1. [critical] Sequential scan with a spatial predicate: no usable GiST index ───────────────────╮
│ Seq Scan on buildings b evaluates st_intersects row by row. PostGIS can answer this predicate    │
│ from a GiST index, but the planner had no index available and fell back to reading the whole     │
│ table.                                                                                           │
│                                                                                                  │
│ filter                  st_intersects(b.geom, '0103000020E61000…+178 hex'::geometry)             │
│ predicates              st_intersects                                                            │
│ estimated_rows          1,479                                                                    │
│ rows_returned           1,206                                                                    │
│ rows_removed_by_filter  2,841,792                                                                │
│ exclusive_time_ms       8408.113                                                                 │
│ shared_blocks           99,625                                                                   │
│                                                                                                  │
│ fix  Build a GiST index on buildings.geom so the predicate can be answered from the index        │
│ instead of by reading every row.                                                                 │
│                                                                                                  │
│ CREATE INDEX CONCURRENTLY buildings_geom_idx                                                     │
│     ON buildings USING GIST (geom);                                                              │
│                                                                                                  │
│ docs https://www.postgis-python.com/advanced-gist-indexing-optimization/                         │
╰─ missing-gist-index @ Gather / Seq Scan on buildings b ──────────────────────────────────────────╯
```

(The second finding, `cold-cache-reads`, is omitted here for length — it reports that the scan read
98,341 of its 99,625 blocks from disk.)

### KNN that never touched the index

```
$ python -m spatial_explain examples/knn_sort.json
EXPLAIN plan  format=json  nodes=3  planning=0.142ms  execution=611.402ms
  0 critical  2 warning  0 info

plan                                       time                         rows (est)  buffers hit/read
Limit                                    0.00ms  █░░░░░░░░░░░░░            10 (10)         902/8,814
  -> Sort                              198.38ms  ███████░░░░░░░       10 (499,504)         902/8,814
     Order By: ((s.geom <-> '0101000020E6…
     [!] knn-without-index - KNN orderin…
    -> Seq Scan on stops s             412.91ms  ██████████████  499,504 (499,504)         902/8,814
       [!] cold-cache-reads - Node reads…

───────────────────────────────────────────── findings ─────────────────────────────────────────────
╭─ 1. [warning] KNN ordering resolved by a sort instead of an index scan ──────────────────────────╮
│ The distance operator appears in a Sort node, so every candidate row was read, measured and      │
│ sorted before LIMIT could discard almost all of it. A GiST index on the geometry column supports │
│ the <-> operator directly and lets the executor walk the index in distance order, stopping after │
│ the requested number of rows.                                                                    │
│                                                                                                  │
│ sort_key         ((s.geom <-> '0101000020E61000…+34 hex'::geometry))                             │
│ rows_sorted      10                                                                              │
│ sort_time_ms     198.377                                                                         │
│ source_relation  stops                                                                           │
│                                                                                                  │
│ fix  Make sure a GiST index exists on the ordered geometry column, that ORDER BY names that      │
│ column directly (no ST_Transform or cast around it), and that the other operand is a constant or │
│ parameter. Index-assisted KNN also requires the ORDER BY to be the only ordering term.           │
│                                                                                                  │
│ CREATE INDEX CONCURRENTLY stops_geom_idx                                                         │
│     ON stops USING GIST (geom);                                                                  │
│                                                                                                  │
│ docs https://www.postgis-python.com/mastering-core-spatial-query-patterns/                       │
╰─ knn-without-index @ Limit / Sort ───────────────────────────────────────────────────────────────╯
```

Note the row counts on the Sort: 10 rows out of an estimated 499,504. The whole table went through
the sort so that `LIMIT 10` could discard it.

### Plain-text plans, non-sargable distance filters

The text parser reads what psql prints, decoration and all. Piping works too:

```
$ python -m spatial_explain examples/distance_join.txt --no-tree
EXPLAIN plan  format=text  nodes=4  planning=0.284ms  execution=19843.902ms
  1 critical  1 warning  0 info

───────────────────────────────────────────── findings ─────────────────────────────────────────────
╭─ 1. [critical] ST_Distance comparison used instead of ST_DWithin ────────────────────────────────╮
│ The join filter on Nested Loop compares st_distance against a constant. That is a function       │
│ result, not an indexable operator, so every candidate row must be measured before it can be      │
│ discarded. ST_DWithin expresses the same test as a bounding-box expansion the GiST index can     │
│ answer directly.                                                                                 │
│                                                                                                  │
│ condition_kind  Join Filter                                                                      │
│ expression      (st_distance(c.geog, s.geog) < '5000'::double precision)                         │
│ comparison      st_distance(c.geog, s.geog) < '5000'::double precision                           │
│ rewrite         ST_DWithin(c.geog, s.geog, '5000'::double precision)                             │
│ rows_returned   6,127                                                                            │
│                                                                                                  │
│ fix  Rewrite the predicate as ST_DWithin(c.geog, s.geog, '5000'::double precision).              │
│                                                                                                  │
│ docs https://www.postgis-python.com/mastering-core-spatial-query-patterns/                       │
╰─ st-distance-not-sargable @ Nested Loop ─────────────────────────────────────────────────────────╯
╭─ 2. [warning] Spatial join executed as a nested loop over a large outer side ────────────────────╮
│ The join drives 24,000 outer rows into the inner side, re-executing it once per row. Nested      │
│ loops are the right shape for a selective spatial join, but at this outer row count the per-loop │
│ cost dominates and any inefficiency on the inner side is multiplied by the outer count.          │
│                                                                                                  │
│ outer_node                   Seq Scan on customers c                                             │
│ outer_rows                   24,000                                                              │
│ join_filter                  (st_distance(c.geog, s.geog) < '5000'::double precision)            │
│ join_time_ms                 19842.551                                                           │
│ rows_removed_by_join_filter  5,735,873                                                           │
│                                                                                                  │
│ fix  Reduce the outer side first (push the non-spatial filters down), and make sure the inner    │
│ side is an index scan on a GiST index rather than a re-scanned sequential scan. For genuinely    │
│ large joins, chunk the outer relation or materialize a coarser join key (a grid cell or          │
│ ST_Subdivide'd geometry) so the box test is cheaper.                                             │
│                                                                                                  │
│ docs https://www.postgis-python.com/mastering-core-spatial-query-patterns/                       │
╰─ spatial-nested-loop @ Nested Loop ──────────────────────────────────────────────────────────────╯
```

### Markdown, for a pull request

```
$ python -m spatial_explain examples/zone_join.txt --format markdown --no-tree
# Spatial EXPLAIN analysis

| | |
| --- | --- |
| Source format | text |
| Plan nodes | 4 |
| ANALYZE data | yes |
| Planning time | 0.331 ms |
| Execution time | 9185.442 ms |
| Findings | 0 critical, 1 warning, 1 info |

## Findings

### 1. Exact spatial predicate with no bounding-box prefilter

- Severity: **warning**
- Rule: `missing-bbox-operator`
- Node: `Nested Loop`

Nested Loop evaluates st_contains with no && bounding-box operator anywhere in the plan. PostGIS
normally rewrites these predicates into an index-backed box test plus an exact recheck; when the
rewrite does not happen — a mismatched SRID, a geography cast, a wrapping function, or a predicate
hidden inside an OR — the exact test runs against every candidate row.

| evidence | value |
| --- | --- |
| predicates | `st_contains` |
| conditions | Join Filter: `st_contains(z.geom, p.geom)` |

**Fix.** Check that both arguments are the same type and SRID, and that the geometry column is
referenced directly. Adding an explicit `a.geom && b.geom` alongside the exact predicate makes the
box test visible in the plan and forces the index consideration.

[Further reading on this topic](https://www.postgis-python.com/mastering-core-spatial-query-patterns/)
```

(Line wrapping added above for the README; the real output leaves long paragraphs on one line.)

### JSON, for CI

```
$ python -m spatial_explain examples/knn_sort.json --format json
{
  "summary": {
    "source_format": "json",
    "analyzed": true,
    "node_count": 3,
    "planning_time_ms": 0.142,
    "execution_time_ms": 611.402,
    "counts": {
      "critical": 0,
      "warning": 2,
      "info": 0
    },
    "worst_severity": "warning"
  },
  "findings": [
    {
      "id": "knn-without-index",
      "severity": "warning",
      "title": "KNN ordering resolved by a sort instead of an index scan",
      ...
```

The document has three top-level keys: `summary`, `findings` (ordered by severity) and `plan` (the
full normalized tree, with each node carrying the `finding_ids` it triggered).

### Gating CI

```
$ python -m spatial_explain examples/zone_join.txt --fail-on critical --no-tree > /dev/null
$ echo $?
0
$ python -m spatial_explain examples/missing_gist_index.json --fail-on critical --no-tree > /dev/null
$ echo $?
2
```

Exit codes: `0` clean (or below the threshold), `1` the input could not be read or parsed, `2` the
`--fail-on` threshold was met.

## How it works

Three separate stages, in three separate places in the code.

**Parsing** (`spatial_explain/parsers/`) turns either input format into one `PlanNode` tree
(`spatial_explain/model.py`). The JSON parser is a straight field mapping and is the one to prefer.
The text parser reconstructs the tree from indentation — a line's tree column is where its text
starts, just past the `->  ` marker — reads the `(cost=...)` and `(actual ...)` trailers with regular
expressions, and folds the indented detail lines (`Filter:`, `Buffers:`, `Heap Blocks:`, …) into the
node above them. Lines it does not recognise are ignored rather than guessed at.

Two derived numbers matter throughout. PostgreSQL reports *per-loop averages*, so total rows are
`rows × loops`; and node timings are *inclusive* of children, so the tool subtracts child time to get
the exclusive time that drives the bars. Parallel-aware nodes are exempted from the loop
multiplication for time, because there `loops` counts concurrent workers, not repeated executions.

**Analysis** (`spatial_explain/rules.py`) walks the tree once and offers every node to every rule.
A rule is a function of `(node, context)` returning `None` or a `Diagnosis`; its id, title, default
severity and documentation link live on the `Rule` wrapper that registers it. That makes each rule a
dozen lines and independently callable from a test with a hand-built node. Recognition of PostGIS
constructs inside condition strings is isolated in `spatial_explain/spatial.py`, which includes a
small paren-matching scanner so that nested calls and geometry literals containing brackets are read
correctly rather than by regex.

**Rendering** (`spatial_explain/renderers/`) is three independent modules over the same `Report`.

### Limitations, honestly

- **It reads deparsed SQL text.** EXPLAIN does not tell us column types, so the tool identifies
  geometry columns by the usual naming conventions (`geom`, `geog`, `the_geom`, `shape`, `wkb_geometry`
  and a few more) and by casts. A geometry column called `footprint_wkb` will be missed, and the
  DDL suggestion is skipped rather than guessed when the column cannot be inferred.
- **Suggested DDL is a starting point, not a migration.** It names the obvious index on the obvious
  column. It does not know about your partitioning, your existing indexes, whether SP-GiST or BRIN
  would suit the data better, or whether a partial index would be smaller. Read it, then decide.
- **Thresholds are heuristics.** "More than 10x off" and "more than 25% of candidates discarded" are
  defaults chosen to be quiet on healthy plans, not laws. All of them are flags.
- **A plan without ANALYZE has little to say.** Estimates alone cannot show a misestimate, a loose
  recheck or a cold cache; those rules simply stay silent. Always capture with
  `EXPLAIN (ANALYZE, BUFFERS)` when you can.
- **`cold-cache-reads` cannot distinguish a genuinely cold first run from index bloat.** It reports
  the ratio and tells you how to tell the difference; it does not claim to know.
- **CTEs, InitPlans and SubPlans** are parsed as ordinary subtrees. Rules apply to them the same way,
  which is usually right and occasionally noisy.

## Configuration

Everything is a command line flag; there is no config file.

| Flag | Effect |
| --- | --- |
| `--input-format {auto,json,text}` | Override format detection (default: auto, by first character, with a fallback to the other parser). |
| `--format {terminal,json,markdown}` | Output renderer. |
| `--fail-on {critical,warning,info}` | Exit `2` when a finding at or above this severity exists. |
| `--no-tree` | Print only the findings. |
| `--disable RULE_ID` | Skip a rule; repeatable. |
| `--list-rules` | Print the registry and exit. |
| `--misestimation-factor N` | Actual/estimated ratio counted as a misestimate (default 10). |
| `--recheck-ratio N` | Fraction of index candidates discarded before complaining (default 0.25). |
| `--nested-loop-rows N` | Outer row count that makes a spatial nested loop notable (default 1000). |
| `--shared-read-blocks N` | Minimum blocks read from disk before reporting cache misses (default 1000). |

The library is usable directly if you want to embed the analysis:

```python
from spatial_explain import Severity, analyze, parse_plan

plan = parse_plan(open("plan.json").read())
report = analyze(plan)
for finding in report.findings:
    print(finding.severity.value, finding.id, finding.node_path)
if report.exceeds(Severity.CRITICAL):
    raise SystemExit("spatial regression")
```

Adding a rule means writing one function in `spatial_explain/rules.py` and decorating it with
`@rule(...)`; it is picked up by the registry and by `--list-rules` automatically.

## Testing

```
./.venv/bin/pip install -r requirements-dev.txt
./.venv/bin/python -m pytest
```

179 tests, no database, no network, no fixtures beyond the files in `examples/`. Every parser field,
every rule (both the firing and the staying-quiet paths), every renderer and every CLI exit code is
covered; one test asserts that each of the seven sample plans produces exactly the findings this
README documents, and another asserts that every registered rule fires on at least one sample. For a
coverage report:

```
./.venv/bin/python -m pytest --cov=spatial_explain --cov-report=term-missing
```

## Further reading

The `docs_url` on each finding points at whichever of these is relevant.

- [Mastering core spatial query patterns](https://www.postgis-python.com/mastering-core-spatial-query-patterns/)
  — `&&`, `ST_DWithin` versus `ST_Distance`, KNN `<->` and spatial join shapes.
- [Advanced GiST indexing and optimization](https://www.postgis-python.com/advanced-gist-indexing-optimization/)
  — partial and composite indexes, index-only scans, reading `EXPLAIN (ANALYZE, BUFFERS)`, and when
  SP-GiST or BRIN beats GiST.
- [Spatial performance monitoring and observability](https://www.postgis-python.com/spatial-performance-monitoring-and-observability/)
  — `pg_stat_statements`, detecting GiST bloat, autovacuum tuning for spatial tables.
- [Spatial schema migrations and evolution](https://www.postgis-python.com/spatial-schema-migrations-and-evolution/)
  — in-place SRID reprojection and concurrent index builds, for when the fix is a schema change.
- [PostgreSQL: Using EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html) — the
  authoritative description of the output this tool parses.

## License

MIT. See [LICENSE](LICENSE).
