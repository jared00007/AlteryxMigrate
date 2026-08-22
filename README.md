# yx2sql

[![CI](https://github.com/jared00007/yx2sql/actions/workflows/ci.yml/badge.svg)](https://github.com/jared00007/yx2sql/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)


Converts Alteryx workflows (`.yxmd` / `.yxmc`) into **Snowflake SQL**, **Oracle
SQL**, or a **Snowpark Python** script — plus a lineage diagram and a conversion
report — **without an Alteryx license**. A `.yxmd` file is plain XML describing a
DAG of tools, which is the same shape as a chain of SQL CTEs (or a sequential
DataFrame script).

## Quick start

```bash
pip install -r requirements.txt
python3 -m alteryx_migrate.cli samples/sales_rollup.yxmd -o out
```

Or with Docker, no Python install required:
```
docker build -t yx2sql .
docker run --rm -v "$PWD/samples:/data" yx2sql /data/sales_rollup.yxmd -o /data/out
```

Produces:

- `out/<name>.sql` — the converted query, as a `CREATE OR REPLACE TABLE ... AS WITH ...`
- `out/<name>_report.md` — tool inventory, coverage %, blockers, sources, validation checklist, Mermaid lineage

Point it at a whole directory to batch-convert:

```bash
python3 -m alteryx_migrate.cli /path/to/workflows -o out
python3 -m alteryx_migrate.cli --list-supported
```

Options:

- `--dialect {snowflake,oracle,generic}` — `snowflake` and `oracle` are implemented
  with real, independently-translated per-dialect SQL; `generic` is accepted but
  produces Snowflake-specific SQL and raises a blocker in the report saying so.
- `--target {sql,snowpark}` — SQL (default) or a Snowpark Python script.
- `--quoted` — emit case-sensitive `"Identifiers"` instead of bare names.

There's also a Streamlit UI (`streamlit run app.py`) — upload a file, pick a
target/dialect, get Language/Report/Lineage tabs back.

## Supported tools

**SQL:** 25 tools convert with real logic (Input, TextInput, Select, Filter,
Formula, MultiRowFormula, MultiFieldFormula, Generate Rows, Text To Columns,
DateTime, Join, Append Fields, Summarize, Sort, Unique, Union, Sample, RegEx,
Running Total, Rank, Tile, Transpose, Cross Tab, Dynamic Rename, Output); Dynamic
Select is registered with a specific diagnostic rather than the generic
"unsupported" fallback.

**Snowpark:** the same 25 tools have parity. Generate Rows is the one hybrid —
Snowpark has no recursive-DataFrame primitive, so it runs the same recursive SQL
CTE via `session.sql(...)` against a temp view; everything else is pure Snowpark
DataFrame API.

Anything else becomes a pass-through with a `TODO` marker and a flagged blocker,
so the generated output still runs end to end and the gaps are explicit rather
than silent. See `docs/TECHNICAL_OVERVIEW.md` for the full tool-by-tool table and
the real ceiling (macros, spatial tools, predictive/R/Python tools, control flow).

## Why the expression translator is the hard part

Alteryx's formula language resembles SQL closely enough to be dangerous. These are
handled explicitly, each with a test:

| Alteryx | Naive guess | Correct |
|---|---|---|
| `\|\|` | string concat | **logical OR** |
| `Substring(s, 0, 3)` | `SUBSTR(s, 0, 3)` | `SUBSTR(s, 1, 3)` — 0- vs 1-indexed |
| `DateTimeDiff(a, b, "days")` | `DATEDIFF(days, a, b)` | `DATEDIFF(days, b, a)` — reversed |
| `"Active"` | identifier | `'Active'` — string literal |
| `!=` | `!=` | `<>` |
| Filter, null predicate | dropped | routed to the **False** anchor |

Each of these produces SQL that runs cleanly and returns wrong numbers. That is the
category of bug this tool exists to prevent, and the reason a converted workflow
still needs the validation checklist in the report. The Snowpark target has its own
parallel set of traps (Python's `and`/`or`/`not` don't work on `Column` objects,
`&`/`|` bind tighter than comparisons) — see `docs/TECHNICAL_OVERVIEW.md` §4.1.

## Architecture

```
parser.py       .yxmd XML  ->  Workflow(tools, edges) + topological sort
                                + Alteryx's own cached output schema, when present
expressions.py  Alteryx formula language -> SQL (Snowflake, Oracle), with warnings
snowpark.py     Alteryx formula language -> Snowpark Python, with warnings
                + its own emitter set (parallel to emitters.py's SQL emitters)
emitters.py     one tool -> one or more SQL CTEs, one function per tool kind
cli.py          walks the DAG, assembles output, renders reports, is the CLI entry point
app.py          a thin Streamlit UI over the same compile_workflow() /
                compile_workflow_snowpark() calls the CLI uses
```

Adding a SQL tool means writing one function in `emitters.py` and registering it in
the `EMITTERS` dict; a Snowpark tool works the same way in `snowpark.py`'s
`SNOWPARK_EMITTERS`. That's the whole extension surface.

## Tests

```bash
python3 -m pytest tests/ -q
```

151 tests. The expression-translation cases are the ones worth reading — they
encode every semantic trap listed above, for both SQL dialects and Snowpark.

## Known gaps

- **Macros** (`.yxmc` referenced from a parent) — detected and flagged, not
  inlined. Everything inside a macro is invisible to the generated output.
- **Join column collision** without a known schema — Alteryx prefixes duplicate
  right-side columns with `Right_`; when the upstream schema isn't known the
  emitter falls back to `l.*, r.*` and flags it.
- **`*Unknown` dynamic fields** — SQL/DataFrames can't express "everything else";
  flagged wherever a tool relies on it.
- Field *types* aren't tracked, so Select-tool type changes aren't emitted as
  casts.
- Spatial, predictive/R/Python, and control-flow tools are a structural ceiling,
  not a gap — see `docs/TECHNICAL_OVERVIEW.md` §5.

## Roadmap

1. Macro inlining — parse the referenced `.yxmc`, splice its tool graph into the
   parent DAG at the macro's position.
2. Schema-aware join collision handling without a cached schema.
3. dbt output mode — one model per branch instead of one long CTE chain.
4. Validation harness — take Alteryx output CSV + generated output results,
   produce the row-count/checksum/null diff automatically.
5. LLM fallback for unmapped expressions, with the deterministic path always
   preferred.
