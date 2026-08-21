# AlteryxMigrate — Technical Overview

**What this is:** a converter that reads Alteryx `.yxmd`/`.yxmc` workflow files (plain
XML) and generates equivalent, reviewable **Snowflake SQL**, **Oracle SQL**, or
**Snowpark Python** — without requiring an Alteryx license, and without pretending
to solve the parts of Alteryx that genuinely have no SQL equivalent.

This document is the technical reference for the tool: architecture, exactly what
converts and what doesn't (and why), how to use it in a real migration, and how to
validate the output. It assumes the reader is evaluating or running an Alteryx →
Snowflake migration and needs to know precisely how much of that work this tool
can carry.

---

## 1. Why this exists

Alteryx workflows are visual DAGs of tools. A `.yxmd` file is the XML serialization
of that DAG — nodes (tools) plus connections (edges). That's structurally the same
shape as a chain of SQL CTEs (`WITH t1 AS (...), t2 AS (...) SELECT ...`), which is
what makes automated conversion possible at all.

It is **not**, however, a mechanical one-to-one translation. Alteryx's formula
language looks like SQL closely enough to be actively dangerous:

| Alteryx | Naive guess | Correct |
|---|---|---|
| `\|\|` | string concat | **logical OR** |
| `Substring(s, 0, 3)` | `SUBSTR(s, 0, 3)` | `SUBSTR(s, 1, 3)` — 0- vs 1-indexed |
| `DateTimeDiff(a, b, "days")` | `DATEDIFF(days, a, b)` | `DATEDIFF(days, b, a)` — reversed |
| `"Active"` | identifier | `'Active'` — string literal |
| `!=` | `!=` | `<>` |
| Filter, null predicate | dropped | routed to the **False** anchor |

Every row in that table is a place a hand migration silently produces SQL that
**runs cleanly and returns the wrong numbers** — the worst class of bug, because
nothing errors and nobody notices until finance asks why the totals don't match.
This tool exists to make every one of those traps an explicit, tested code path
instead of a hope.

---

## 2. Architecture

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

**The core model:** `compile_workflow()` walks the DAG in topological order. Each
tool gets handed its resolved upstream CTE name(s) and emits one or more
`(cte_name, sql_body)` pairs. Unrecognized tool kinds fall through to
`emit_passthrough`, which still emits a valid (pass-through) CTE with a `TODO`
comment and a flagged blocker — so **the generated SQL always runs end to end**,
and every gap is a visible, itemized line in the report rather than a silent
omission.

### 2.1 What makes this possible: the file format

Every Alteryx **workflow** — what you build and save in Designer — is a
`.yxmd` file (a macro built to be embedded in another workflow is `.yxmc`;
same format). Neither is proprietary binary. Open one in a text editor and
it's plain XML: a `<Nodes>` block (one `<Node>` per tool on the canvas) and a
`<Connections>` block (the wires between them). That XML *is* the workflow —
Designer doesn't compile it into something else first, it reads this file
directly, which is exactly why a tool outside Designer can read it too.

A single tool, verbatim from a real downloaded workflow (this is the config
for the Text To Columns tool added earlier in this document):

```xml
<Node ToolID="38">
  <GuiSettings Plugin="AlteryxBasePluginsGui.TextToColumns.TextToColumns">
    <Position x="210" y="414"/>
  </GuiSettings>
  <Properties>
    <Configuration>
      <Field>Field_1</Field>
      <ErrorHandling>Last</ErrorHandling>
      <RootName>Col</RootName>
      <Delimeters value=","/>
      <NumFields value="3"/>
    </Configuration>
  </Properties>
</Node>
```

`Plugin` says which tool this is; `Configuration` is that tool's own
settings, in whatever shape that specific tool happens to store them (no
shared schema across tool types — this is why the codebase has one parsing
function per tool kind, not a generic reader). The wiring between tools is
just as plain:

```xml
<Connection>
  <Origin ToolID="37" Connection="Output"/>
  <Destination ToolID="38" Connection="Input"/>
</Connection>
```

`parser.py` reads every `<Node>` into a `Tool`, every `<Connection>` into an
edge, and topologically sorts the result — that's the entire "read an
Alteryx file" step, maybe 200 lines. **The hard part was never reading the
XML.** It's everything described in §1: knowing what each of ~30 different
`Configuration` shapes *means* well enough to emit correct SQL, and knowing
Alteryx's formula language well enough not to fall into its dozen or so
silent-wrong-answer traps.

One real distinction worth being precise about: this only applies to
`.yxmd`/`.yxmc` **workflow definitions**. A `.yxdb` file is a different
thing entirely — Alteryx's binary data-cache format, an actual snapshot of
rows, not a description of tool logic. There's no workflow to convert inside
one; it's the *output* of running a workflow, not the workflow itself.

**Why isn't this already a mainstream, off-the-shelf product?** A few real
reasons, not just "nobody thought of it":

- **The format is technically open but functionally undocumented.** Alteryx
  doesn't publish a schema for `Configuration`'s shape per tool — every one
  of the ~30 shapes this tool understands was worked out by opening real
  files and reading them, tool by tool, the same way `docs/TECHNICAL_OVERVIEW.md`
  itself was built. That's slow, unglamorous, and easy to get subtly wrong
  in a way that doesn't show up until someone checks the numbers — which
  raises the bar for anyone shipping this as a serious product rather than a
  one-off internal script.
- **The dangerous part is semantic, not structural.** Parsing the XML is
  trivial; translating Alteryx's formula language (`||` means OR, not
  concat; `Substring` is 0-indexed; `DateTimeDiff`'s arguments are reversed
  from the SQL equivalent — see §1) is the actual product. Getting *that*
  wrong produces SQL that runs cleanly and silently returns the wrong
  numbers — a much scarier failure mode to ship than a crash, which is
  exactly the kind of risk that keeps ambitious general-purpose tooling from
  getting built casually.
- **Alteryx's tool surface is large and long-tailed.** The ~25 tools this
  document covers handle the clean/filter/join/rollup core that most
  workflows are actually built from — but Alteryx ships 260+ tools total,
  including spatial, predictive/R, and macros with genuinely no SQL
  equivalent (§5). Covering the common core well is tractable, which is
  what this project targets; covering *everything* convincingly is a much
  larger, more open-ended effort, and few teams take that on without an
  active reason to.
- **Incentives point away from this getting built centrally.** Alteryx has
  no reason to make leaving easier. Warehouse vendors focus their tooling
  investment on their own ingestion/transformation story (dbt, Snowpark,
  Tasks), not on translating a specific competitor's legacy workflow format
  — it's nobody's core roadmap item unless they're the one paying the
  license.
- **It sits at an unusual intersection of skills and motivation.** Building
  this well needs someone comfortable with both warehouse SQL/DataFrame
  internals *and* the patience to reverse-engineer a legacy tool's file
  format line by line — and, realistically, a concrete reason to do it (an
  actual licensing-cost pressure, like the one motivating this project).
  That combination is uncommon enough that most of this work happens ad hoc,
  inside whichever specific company is feeling the cost, rather than as a
  known, widely-adopted product. (Worth being honest about the limits of
  this claim: there may well be boutique consultancies or narrower
  commercial tools doing pieces of this that simply aren't visible from
  here — the point isn't that this is unprecedented, it's why it isn't a
  household-name category the way database-migration tooling is.)

### 2.2 Schema awareness

A tool like Formula can overwrite an existing field. Naively that becomes
`SELECT *, expr AS Amount FROM ...` — which, if `Amount` already existed upstream,
is a duplicate-column error. Solving this properly requires knowing the upstream
column list, which the raw XML mostly doesn't give you.

Two things make it tractable:

1. **Structural inference.** Several tools fully determine their own output schema
   from their own config, independent of whether upstream is known: Select
   (explicit field list), Summarize (group-by + aggregate aliases), TextInput
   (explicit field list). Once one of these appears in a chain, every schema-aware
   tool downstream of it benefits, propagated through pass-through tools (Filter,
   Sort, Sample, Unique) automatically.
2. **Alteryx's own cache.** Alteryx stores the last-resolved output schema
   directly in the XML (`Properties/MetaInfo/RecordInfo`) for any tool whose
   schema *can't* be derived from its own config — Input (depends on an external
   DB/file it validated against) and Cross Tab / Dynamic Rename (depend on actual
   data values). **This is only present if the workflow was run/validated in
   Designer after its last edit and re-saved** — but when it is, it's authoritative:
   Alteryx already resolved it against real data, so this tool doesn't have to
   guess.

When the schema is known, duplicate-column risk is resolved with a real explicit
column list (portable across dialects, no `EXCLUDE` dependency). When it isn't,
every affected emitter falls back to the old `SELECT *, ...` shape with an
explicit flagged warning — never a silent guess.

The same cached-schema mechanism is what makes **Cross Tab** and **Dynamic
Rename** possible at all (see §4).

---

## 3. Supported tools — SQL (Snowflake & Oracle)

**25 tools convert with real logic; 1 more (Dynamic Select) is registered with a
specific diagnostic rather than falling through to the generic "unsupported"
message.**

| Tool | Notes |
|---|---|
| Input | Classifies source as table / inline query / file. Files get a flagged landing-table suggestion (`RAW.<NAME>`) — there's no warehouse equivalent for a filesystem path. |
| TextInput | Hardcoded rows → `VALUES`. Schema always known. |
| Select | Explicit projection + rename. Schema always known (unless `*Unknown` wildcard is kept). |
| Filter | Both anchors. Alteryx routes NULL-predicate rows to **False**, not True — handled via `NOT COALESCE(pred, FALSE)`. |
| Formula | Layered one CTE per field (later fields can reference earlier ones, matching Alteryx's top-to-bottom evaluation). Duplicate-column-safe when schema is known. |
| MultiRowFormula | `[Row-1:Field]` / `[Row+2:Field]` → `LAG`/`LEAD` window functions. Partition from `GroupByFields`; **the row order is a placeholder `ORDER BY 1`, flagged for manual correction** — Alteryx used physical stream order (usually the upstream Sort), which isn't otherwise recoverable from the XML. |
| MultiFieldFormula | One expression applied across N fields; `[_CurrentField_]`/`[_CurrentFieldName_]` substituted per field before translation. |
| Generate Rows | `Expression_Init`/`_Cond`/`_Loop` → a **recursive CTE**. Verified against a real downloaded workflow and executed end-to-end in DuckDB — includes the "one row per day an account's been open" pattern. Flips the whole `WITH` clause to `WITH RECURSIVE`. |
| Join | Left/Join/Right anchors. **Real `Right_`-prefix collision handling** (matching Alteryx's actual behavior) when both sides' schemas are known; flagged `l.*, r.*` fallback otherwise. |
| Append Fields | Cartesian product (`CROSS JOIN`) of Target × Source. |
| Summarize | Group-by + 13 aggregate actions. Schema always known. |
| Sort | `ORDER BY`. Flagged: sort order isn't guaranteed to survive a downstream CTE. |
| Unique | `ROW_NUMBER() OVER (PARTITION BY keys)`. Explicit column list (drops the helper `_rn` column) when schema is known; Snowflake `EXCLUDE` when not; flagged fallback for other dialects. |
| Union | `UNION ALL` across all inputs. |
| Sample | `LIMIT n` for "First N" mode only — Last/Skip/1-of-every-N/percentage modes are flagged, not silently mistranslated. |
| RegEx | All 4 real modes: **Match** (`RLIKE`/`REGEXP_LIKE`), **Replace** (`REGEXP_REPLACE`, duplicate-column-safe), **ParseComplex**/**ParseSimple** (`REGEXP_SUBSTR` per capture group). Split-to-rows is flagged, not faked (needs a table-generating function). |
| Text To Columns | 'Split to Columns' mode only, verified against a real workflow (including its documented expected output). Delimiters are a **character set**, not a literal substring — `STRTOK` on Snowflake, `REGEXP_SUBSTR` on Oracle (no `STRTOK` there). `ErrorHandling='Last'` (the verified case) gives the final column the *remainder* of the string via `REGEXP_INSTR` position lookup, not just the next token. 'Split to Rows' mode has an unverified XML shape and is flagged, not guessed. |
| DateTime | Both directions: `IsFrom=False` → `TO_DATE`/`TO_TIMESTAMP` (picked by whether the format has a time component), `IsFrom=True` → `TO_CHAR`. Translates the DateTime **tool's** own letter-token format mask (`dd-Mon-yy`) — a different, case-sensitive vocabulary from the formula language's `%`-style `DateTimeParse`/`DateTimeFormat` tokens: lowercase `mm` is minutes, uppercase `MM` is month, mapped explicitly rather than guessed. Verified end-to-end against a real workflow's documented input/output pair. |
| Running Total | `SUM() OVER (PARTITION BY ... ORDER BY 1)`, same placeholder-order caveat as MultiRowFormula. |
| Rank | Ordinal/Competition/Dense → `ROW_NUMBER`/`RANK`/`DENSE_RANK`. |
| Tile | EqualRecords method → `NTILE`. Other methods (EqualSum, SmartTile, Manual, Unique) flagged — no confirmed XML schema and no single-window-function equivalent. |
| Transpose | KeyFields pass through; selected DataFields → `UNION ALL` of `(keys, 'field_name' AS Name, field AS Value)`. Fully self-contained from its own config — no cached-schema dependency. |
| **Cross Tab** | **Conditional aggregation** (`SUM(CASE WHEN header = 'value' THEN data ELSE NULL END)`) built from Alteryx's cached resolved header values. Verified against a real workflow — reproduces Alteryx's own output column names exactly. Falls back to a flagged blocker if no cache is present (the distinct pivot values genuinely can't be known from structure alone). |
| **Dynamic Rename** | Pairs the cached post-rename schema positionally against the known upstream schema. Verified against a real workflow chained directly off a Cross Tab. Flagged blocker without both schemas. |
| Dynamic Select | **Not converted** — `FieldTypes` mode needs field-type tracking (not implemented); `Formula` mode evaluates a per-field-name predicate that would need a small expression evaluator (not implemented). Registered so the report says exactly why, instead of a generic "unsupported tool" message. |
| Output | `CREATE OR REPLACE TABLE <target> AS`. Handles multi-output workflows (repeats the CTE chain per statement, flagged as a candidate for materializing shared steps as views). |

**Not yet built (Tier 2 candidates):** none currently identified as both tractable
and unbuilt — the remaining gap is Tier 3 below.

### 3.1 Dialect differences that are actually handled

Snowflake and Oracle get **independently translated** SQL, not one dialect with
find-and-replace:

- `LEFT`/`RIGHT` (Snowflake has them) → `SUBSTR` construction (Oracle doesn't)
- `CONTAINS`/`STARTSWITH`/`ENDSWITH` (Snowflake) → `INSTR` (Oracle)
- `DATEDIFF`/`DATEADD` (Snowflake) → explicit unit-based arithmetic /
  `ADD_MONTHS`/`MONTHS_BETWEEN` (Oracle has no `DATEDIFF`/`DATEADD` at all)
- `YEAR()`/`MONTH()`/`DAY()` (Snowflake) → `EXTRACT(... FROM ...)` (Oracle)
- `SELECT * EXCLUDE (...)` (Snowflake/DuckDB) → no Oracle equivalent; falls back to
  an explicit column list when the schema is known, a flagged risk when it isn't
- `LISTAGG(...)` needs `WITHIN GROUP (ORDER BY ...)` on Oracle, not on Snowflake
- Regex literal escaping: **Snowflake's string literals process backslash escapes
  by default** (so a literal backslash must be doubled), **Oracle's do not** (doubling
  there corrupts the pattern — a backreference like `\1` becomes a literal `\\1`).
  Handled per-dialect; verified this exact case against a real regex backreference
  pattern from a downloaded workflow.
- Functions with no clean Oracle equivalent (`ReverseString`, `MD5`) are flagged
  with a specific suggested workaround, not silently wrong.

---

## 4. Supported tools — Snowpark Python

**25 of the 26 SQL tool kinds have Snowpark parity** — every SQL tool with real
translation logic. The only gap is `Dynamic Select`, which is diagnostic-only on
the SQL side too (flagged as a blocker there, not silently skipped) — so there is
no real capability difference between the two targets today, only a shared,
explicitly-flagged limitation.

Text To Columns and DateTime call `F.builtin("strtok"/"regexp_instr"/"substr"/
"to_date"/"to_timestamp"/"to_char")` rather than a directly-wrapped Python method
— `builtin()` invokes the identical underlying Snowflake SQL function the SQL
target already uses, so the two targets can't drift apart on these two tools'
behavior the way a separately-guessed Python API surface could.

Snowpark is a genuinely separate code-generation target, not a wrapper around the
generated SQL — each tool becomes a real DataFrame operation
(`df.filter(...)`, `df.join(...)`, `df.with_column(...)`), producing a script
that's debuggable and composable as Python, not one opaque SQL statement. The one
exception is **Generate Rows**: Snowpark has no recursive-DataFrame primitive, so
that emitter is a deliberate hybrid — it registers the upstream DataFrame as a
temp view and runs the same `WITH RECURSIVE` CTE the SQL target already produces
via `session.sql(...)`, handing the resulting DataFrame back into the chain. Every
other tool is pure Snowpark DataFrame API, no embedded SQL.

`MultiRowFormula` required a second, parallel row-context-aware expression
translator — the SQL side's `multi_row=` mechanism (LAG/LEAD placeholder
substitution) doesn't carry over directly, since Snowpark's `Window` API and
`F.lag`/`F.lead` calls needed their own placeholder-substitution pass to avoid
being re-mangled by the later call-rewriting step. That work is done; both
translators now support `[Row-1:Field]`/`[Row+2:Field]` syntax.

### 4.1 Snowpark-specific traps handled

Snowpark's `Column` API introduces its own failure class, distinct from SQL's:

- **Python's `and`/`or`/`not` silently don't work** on `Column` objects (Snowpark
  requires `&`/`|`/`~`).
- **`&`/`|` bind *tighter* than comparisons in Python** — `a > 1 | b > 2` parses as
  `a > (1 | b) > 2` without explicit parens. This is the single highest-value
  correctness feature in the Snowpark translator: every `||`/`&&`/`AND`/`OR`
  (including the word forms, which needed the same quote-aware literal-protection
  fix as the SQL translator's keyword pass) is resolved via a **recursive
  top-level split with explicit parens around each side**, not a naive text swap.
- Alteryx's bare `=` (equality, like SQL) must become Python `==` — the original
  gap here produced `col('x') ==` (a syntax error), caught via execution testing,
  not just `ast.parse`.
- `IF/THEN/ELSEIF/ELSE/ENDIF` (not just `IIF()`) required real segment parsing —
  finding top-level `THEN`/`ELSEIF`/`ELSE`/`ENDIF` boundaries while tracking quote,
  paren, *and nested-IF* depth simultaneously (a branch can itself contain a
  nested IF block) — translated to a `F.when(...).when(...).otherwise(...)`
  chain. An `IF` with no `ELSE` correctly omits `.otherwise(...)` rather than
  synthesizing a fake default, since Snowpark's chain already returns `NULL` for
  unmatched rows, matching Alteryx.
- Unlike raw SQL's `SELECT *, expr AS target`, Snowpark's `.with_column()`
  **replaces an existing column of the same name in place** — the
  Formula-overwrite duplicate-column bug class structurally doesn't exist on this
  path at all.

---

## 5. What's not built — SQL and Snowpark

Applies identically to both output targets — nothing here is a SQL-only or
Snowpark-only gap, since Snowpark parity tracks SQL's coverage 1:1 (§4). Not
included below: **Cross Tab** and **Dynamic Rename**, which *are* built (§3)
but need Alteryx's cached output schema present in the file — that's a
data-availability condition on an implemented tool, not an unbuilt one.

| Tool | What it does | Potential build | Status |
|---|---|---|---|
| Dynamic Select (`FieldTypes` mode) | Selects fields dynamically by their runtime *type* (e.g. "keep all Date fields"). | Needs field **types**, not just names, tracked through `known_schema` — an architecture extension, not a one-off function. | Not built — needs type-tracking that doesn't exist anywhere in the schema-awareness system yet. |
| Dynamic Select (`Formula` mode) | Selects fields dynamically by evaluating a small predicate against each candidate field *name*. | A small compile-time expression evaluator for the FieldName-predicate subset. | Not built — scoped out, not started. |
| Create Points | Combines two numeric fields (e.g. `Lon`/`Lat`) into one spatial "point" object other spatial tools consume. Real config verified: `<Fields fieldX="Lon" fieldY="Lat"/>`. | `ST_MAKEPOINT(lon, lat)` — Snowflake has this natively. | Not built. Snowflake's `GEOGRAPHY` type computes geodesic (WGS84 great-circle) distance by default; needs validation against real Alteryx spatial output before trusting the numbers, same bar as everything else here. |
| Find Nearest | Nearest-neighbor match: for each row in one point set, find the closest point(s) in another, within a max distance/count. Real config verified (Target/Universe anchors, `HowMany`, `MaxDistance`). | `ST_DISTANCE(a, b)` + `QUALIFY ROW_NUMBER() OVER (PARTITION BY source ORDER BY distance) <= HowMany`, filtered by `MaxDistance`. | Not built. Same geodesic-vs-Alteryx-engine caveat as Create Points. |
| Buffer | Expands a point/line/polygon by a distance, producing a new polygon. | `ST_BUFFER(geom, distance)` — Snowflake has this natively. | Not built, XML shape unverified against a real file. |
| Distance | Computes distance between two spatial objects as a field. | `ST_DISTANCE(a, b)`. | Not built, XML shape unverified against a real file. |
| Spatial Match | Joins rows where one spatial object relates to another (contains/intersects/within). | `ST_CONTAINS`/`ST_INTERSECTS`/`ST_DWITHIN`, depending on match mode. | Not built, XML shape unverified against a real file. |
| Predictive / R / Python tools (Linear Regression, Decision Tree, the R tool, the Python tool, etc.) | Fit or score a statistical model, or execute arbitrary code. | — | **Not possible.** Not a data transformation; genuinely out of scope for a SQL/DataFrame generator, not a gap to close. |
| Reporting tools (Report Text, Render, Layout, Email, Interactive Chart, Table) | Render a document/image or send a message. | — | **Not possible.** Same reasoning — output is a document or a side effect, not a data transform. |
| Control-flow tools (Block Until Done, Detour, Conditional Runner) | Procedural branching/sequencing of the workflow itself. | — | **Not possible under the current architecture.** Breaks the "one DAG → one deterministic output" assumption every emitter in this tool is built on. |
| Macros (`.yxmc` referenced from a parent workflow) | Reusable sub-workflows, including iterative/batch macros with loop-until-convergence logic. | Parse the referenced `.yxmc`, splice its tool graph into the parent DAG at the macro's position. | **Not built, but genuinely buildable** — a real, bounded feature (unlike the rows above). Currently deprioritized, not attempted. |

**Rule of thumb from real testing:** pure clean/filter/join/rollup pipelines land
90%+ automated today, often 100%. Workflows leaning on macros, spatial, or
predictive tools will be meaningfully lower — and for every row above marked
**Not possible**, that's a structural fact about the problem, not a gap this
tool failed to close.

---

## 6. Validation

Every generated report ends with the same checklist — run these against the
Alteryx output before signing off on any converted workflow:

1. Row count matches, per output.
2. Column-level checksums on every numeric field (`SUM`, `SUM(ABS())`).
3. Null counts per column.
4. Distinct counts on all join keys, before and after each join.
5. Spot-check 20 rows at the extremes (max, min, most recent).

Beyond that checklist, the report itemizes every translation decision that needs
a human look, split by severity:

- **Blocker** — something couldn't be translated at all (unsupported tool kind,
  missing join keys, unresolvable Cross Tab/Dynamic Rename).
- **Review** — translated, but needs a specific verification (a placeholder
  `ORDER BY`, an assumed output field name, a dialect-specific caveat).
- **Info** — translated cleanly, noted for awareness (dropped fields, sources
  referenced, sort order not guaranteed downstream).

Nothing is silently "probably fine" — if the tool isn't confident, it says so and
names exactly what to check.

---

## 7. Migration methodology

A suggested workflow for using this tool on a real migration project:

1. **Inventory.** Run `alteryx_migrate --list-supported` against the target dialect/tool
   set to know the ceiling before starting. Batch-convert the full workflow
   directory (`alteryx_migrate /path/to/workflows -o out`) to get a coverage number and
   blocker count per workflow — this is the triage signal for sequencing the
   migration (start with the highest-coverage, lowest-blocker workflows).
2. **Convert.** For SQL, choose `--dialect snowflake` or `--dialect oracle`
   explicitly — don't rely on the default. For a Python-native pipeline
   (Airflow, dbt Python models), use `--target snowpark`, keeping in mind its
   narrower tool coverage (§4).
3. **Review the report,** not just the SQL/Python. Every blocker and review item
   is a specific, named thing to check — this is the actual migration-engineer
   work product, not the generated code itself.
4. **Re-run in Designer once, if possible,** for any workflow that hits a Cross
   Tab / Dynamic Rename blocker with no cached schema — a single successful run
   with a live connection populates the cache this tool reads, and the *same*
   conversion will resolve automatically afterward.
5. **Validate** against the checklist in §6, using the real Alteryx output as
   ground truth.
6. **Hand-convert what's flagged as Tier 3** (§5) — budget for this explicitly
   rather than discovering it mid-migration.

---

## 8. Setup & usage

```bash
pip install lxml
python -m alteryx_migrate.cli samples/sales_rollup.yxmd -o out
python -m alteryx_migrate.cli /path/to/workflows -o out --dialect oracle
python -m alteryx_migrate.cli /path/to/workflows -o out --target snowpark
python -m alteryx_migrate.cli --list-supported
```

For an interactive UI (upload a file, pick a target/dialect, see the SQL/Python,
report, and lineage diagram inline):

```bash
pip install streamlit
streamlit run app.py
```

---

## 9. Codebase reference

| File | Lines | Role |
|---|---:|---|
| `alteryx_migrate/parser.py` | 235 | XML → `Workflow(tools, edges)`, topological sort, cached-schema extraction |
| `alteryx_migrate/expressions.py` | 674 | Alteryx formula language → SQL (Snowflake & Oracle) |
| `alteryx_migrate/emitters.py` | 1,422 | One function per SQL tool kind (26 kinds) |
| `alteryx_migrate/snowpark.py` | 1,749 | Snowpark expression translator + emitters (25 kinds) + script renderer |
| `alteryx_migrate/cli.py` | 293 | DAG walk, orchestration, CLI entry point |
| `app.py` | 111 | Streamlit UI over the same `compile_workflow`/`compile_workflow_snowpark` calls |
| `tests/test_alteryx_migrate.py` | 1,009 | SQL-side tests |
| `tests/test_snowpark.py` | 705 | Snowpark-side tests |

**108 tests**, all passing, run via `python -m pytest tests/ -q`. Test coverage is
weighted toward the expression-translation traps (§1) and the correctness bugs
found by testing against real downloaded Alteryx workflows rather than synthetic
examples — several genuine bugs (an under-decremented indegree in the topological
sort, unquoted numeral field names being misread as SQL positional references,
a wrong XML path for Filter's "Simple" mode, Snowpark's `&`/`|` precedence trap)
were only found this way, not by construction.

**Extending it:** adding a new SQL tool kind means writing one function in
`emitters.py` and registering it in `EMITTERS`. Get the real XML schema from an
actual exported `.yxmd` before writing it — several tools in this codebase had
their config shape corrected after checking against real downloaded workflows
(Filter's Simple mode, MultiRowFormula, Generate Rows, Rank, Tile, Cross Tab, and
Dynamic Rename all differ from what a first guess at the schema would produce).
