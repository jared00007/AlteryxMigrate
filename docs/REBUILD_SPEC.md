# AlteryxMigrate — Full Rebuild Specification

This document contains everything needed to rebuild this project from zero,
for handoff to another model/engineer with no access to this codebase. It is
not a summary — it is the actual source of every file, plus the reasoning
behind every non-obvious decision, the exact XML shapes each tool's config
was verified against, and the testing/build methodology used to get here.

**If you are the model rebuilding this: read this whole document before
writing code.** The order sections appear in below is also the recommended
build order. Do not skip the "why" callouts — most of them exist because a
naive first attempt produced code that ran without error and returned wrong
answers, which is the single most expensive class of bug in this domain.

---

## 0. What this is, in one paragraph

A converter that reads Alteryx Designer workflow files (`.yxmd`/`.yxmc`,
plain XML) and generates equivalent, reviewable **Snowflake SQL**, **Oracle
SQL**, or a **Snowpark Python** script — without needing an Alteryx license
to do the conversion, and without silently producing wrong numbers on the
formula-language traps that make this harder than it looks. Unsupported
tools still produce valid, runnable output (a flagged pass-through), so the
generated code always executes end-to-end and every gap is a visible,
itemized line in an accompanying report rather than a silent omission.

Three deliverables per conversion: the generated code, a Markdown coverage
report (tool inventory, blockers, validation checklist), and a Mermaid
lineage diagram.

---

## 1. The Alteryx file format

A `.yxmd` file (a saved workflow) and a `.yxmc` file (a macro — same shape,
built to be embedded in another workflow) are **plain XML**. Not a
proprietary binary format, not compiled — Designer reads this file directly.
`.yxdb` is a *different* thing entirely: a binary data-cache snapshot (rows
of actual data), not a workflow definition. There is no tool logic inside a
`.yxdb` file and nothing to convert from one.

### 1.1 Top-level shape

```xml
<AlteryxDocument yxmdVer="...">
  <Nodes>
    <Node ToolID="38">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextToColumns.TextToColumns">
        <Position x="210" y="414"/>
      </GuiSettings>
      <Properties>
        <Configuration>
          <!-- tool-specific settings; shape differs per tool kind -->
        </Configuration>
        <Annotation DisplayMode="0">
          <Name/>
          <DefaultAnnotationText>optional user note</DefaultAnnotationText>
        </Annotation>
        <MetaInfo connection="Output">
          <RecordInfo>
            <Field name="Col1" source="..." type="V_String" size="..."/>
            <!-- one per output column, ONLY present if the workflow was
                 run/validated in Designer after its last edit -->
          </RecordInfo>
        </MetaInfo>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll"
                      EngineDllEntryPoint="AlteryxTextToColumns"/>
    </Node>
    <!-- one Node per tool on the canvas -->
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="37" Connection="Output"/>
      <Destination ToolID="38" Connection="Input"/>
    </Connection>
    <!-- one Connection per wire between tools -->
  </Connections>
  <Properties>
    <Meta>
      <Name>Workflow display name</Name>
    </Meta>
  </Properties>
</AlteryxDocument>
```

### 1.2 What each piece means

- **`Node/@ToolID`** — a unique integer (as a string) identifying this tool
  instance on the canvas. Referenced by `Connection/Origin` and
  `/Destination`.
- **`GuiSettings/@Plugin`** — a dotted string like
  `AlteryxBasePluginsGui.TextToColumns.TextToColumns` or
  `AlteryxSpatialPluginsGui.CreatePoints.CreatePoints`. **The last dotted
  segment is the tool kind** — this is the primary dispatch key the whole
  system is built around. A few plugin names don't match their conceptual
  tool name and need an override table (see §3, `KIND_OVERRIDES`).
- **`Properties/Configuration`** — the tool's own settings. **No shared
  schema across tool kinds** — Filter's config looks nothing like
  CrossTab's. This is why the architecture is one parsing/emitting function
  per tool kind, not a generic reader.
- **`Properties/Annotation/DefaultAnnotationText`** — the user-visible note
  attached to a tool on the canvas. Sometimes used as a fallback data source
  hint (e.g. an Input/Output tool with no `File` element but an annotation
  naming the table).
- **`Properties/MetaInfo[@connection='Output']/RecordInfo/Field`** —
  **Alteryx's own cached output schema.** Only present if the workflow was
  run/validated in Designer after its last edit. This is the single most
  important piece of "extra" information available beyond the tool DAG
  itself — see §5 (Schema awareness) for why it matters. Each `Field` has a
  `source` attribute that, for certain tools (CrossTab, DynamicRename),
  encodes information about *how* that column was derived — e.g. CrossTab's
  source string looks like `CrossTab:Header:Name:two or more races:Sum:`,
  where `two or more races` is the actual resolved pivot header value. This
  is the *only* place that value exists anywhere in the file.
- **`EngineSettings/@Macro`** — present (non-empty) when a `Node` is a macro
  reference (a `.yxmc` embedded in this workflow). Not currently resolved
  (macro inlining is a documented, deprioritized gap — see §9).
- **`ChildNodes`** — a `Node` that has this child element is a **Container**
  (a visual grouping box on the canvas), not a real data-flow tool. It never
  appears in `Connections` itself. Its own `<Node>` element must be skipped
  entirely (not run through the emitter pipeline as a false "unsupported
  tool" blocker) — but its *actual child tools*, nested inside, are still
  found by the same recursive `.//Node` search and processed normally.
- **`Connection/Origin` / `Connection/Destination`** — each has `@ToolID`
  and `@Connection` (the anchor name — `"Output"`/`"Input"` for most tools,
  but `"True"`/`"False"` for a Filter, `"Left"`/`"Join"`/`"Right"` for a
  Join, `"Unique"`/`"Duplicate"` for a Unique tool). This is how a
  multi-output tool's different downstream paths are distinguished.

### 1.3 Two tool kinds that must be excluded entirely

- **`TextBox`** — a canvas annotation/note. No input or output anchors at
  all. Very common in real workflows. If processed like a normal tool, it
  shows up as a false "unsupported/manual" blocker.
- **`BrowseV2`** — a preview/debug terminal. Has an input anchor but nothing
  downstream ever reads its output. Same false-blocker problem if not
  excluded.

Both are filtered out at parse time, before they ever reach the emitter
dispatch table.

---

## 2. Architecture

```
parser.py       .yxmd/.yxmc XML -> Workflow(tools, edges) + topological sort
                                    + Alteryx's own cached output schema, when present
expressions.py  Alteryx formula language -> SQL (Snowflake, Oracle), with warnings
snowpark.py     Alteryx formula language -> Snowpark Python, with warnings
                + its own emitter set (parallel to emitters.py's SQL emitters)
emitters.py     one tool -> one or more SQL CTEs, one function per tool kind
cli.py          walks the DAG, assembles output, renders reports, CLI entry point
app.py          a thin Streamlit UI over compile_workflow()/compile_workflow_snowpark()
```

**Package name:** `alteryx_migrate` (a Python package directory with these
five modules plus `__init__.py`). Display/brand name in docs and UI:
**AlteryxMigrate**.

**The core execution model** (identical shape for both SQL and Snowpark,
implemented twice with different output shapes — see §2.1):

1. Parse the file into a `Workflow` (tools + edges).
2. Walk `workflow.topological_order()`.
3. For each tool, resolve its upstream CTE-name(s)/DataFrame-variable(s)
   from what earlier tools already produced.
4. Look up an emitter function by `tool.kind` in a dispatch dict. If found,
   call it — it returns a list of `(name, code)` pairs (usually one, but
   multi-step tools like Formula or Text To Columns emit a *chain*, one
   layer per field, since Alteryx evaluates formula fields top-to-bottom
   and a later field can reference an earlier one).
5. If no emitter is found, fall through to a **pass-through** function that
   still emits valid, runnable code (`SELECT * FROM {src}` / `{var} = {src}`)
   with a `TODO` comment, plus a flagged **blocker** issue. This is why the
   generated output always runs end-to-end even when coverage isn't 100%.
6. Track every emitted `(name, code)` pair, plus warnings/issues, plus a
   running `known_schema` map (see §5).
7. After the walk: render the final code (a `WITH` block of CTEs for SQL, a
   flat sequence of `var = ...` lines for Snowpark), a lineage diagram
   (Mermaid, from the raw tool/edge graph — no per-tool logic needed), and a
   Markdown report (tool inventory table, issues grouped by severity,
   sources/targets referenced, a fixed validation checklist).

### 2.1 Why two parallel implementations, not one with a `dialect="snowpark"` flag

Snowpark isn't "SQL with different syntax" — it's a different **paradigm**
(a DataFrame API: `.filter()`, `.with_column()`, `.join()`, not `SELECT`
statements), with its own distinct correctness traps (see §7). Trying to
share one code path between "emit a SQL string" and "emit a Python DataFrame
expression" would mean constant special-casing inside every function. Two
parallel modules — `emitters.py`/`expressions.py` for SQL,
`snowpark.py` (self-contained, imports helpers from the other two but adds
its own translator class and its own emitter dict) for Snowpark — with the
same DAG-walking shape reimplemented in each, is far more maintainable, and
lets one target evolve without touching the other's tests.

---

## 3. `alteryx_migrate/parser.py` — full source

```python
"""Parse a .yxmd / .yxmc file into a directed graph of tools.

A .yxmd file is plain XML: a flat list of <Node> elements plus a <Connections>
block describing the edges. That is a DAG, which is exactly the shape of a
SQL CTE chain.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree

# Plugin string -> short kind. Alteryx plugin names look like
# "AlteryxBasePluginsGui.Filter.Filter"; the middle segment is the useful part.
KIND_OVERRIDES = {
    "DbFileInput": "Input",
    "DbFileOutput": "Output",
    "AlteryxSelect": "Select",
    "MultiRowFormula": "MultiRowFormula",
    "MultiFieldFormula": "MultiFieldFormula",
    "TextInput": "TextInput",
}

# Tool kinds with no real data-transformation role: TextBox is a canvas
# annotation (no anchors at all), BrowseV2 is a preview/debug terminal (an
# input with nothing downstream ever reading its output). Excluded entirely
# rather than run through the emitter pipeline as false "manual" blockers.
NON_DATA_FLOW_KINDS = {"TextBox", "BrowseV2"}

# Which output anchors each tool kind exposes.
OUTPUT_ANCHORS = {
    "Filter": ["True", "False"],
    "Join": ["Left", "Join", "Right"],
    "JoinMultiple": ["Output"],
    "Unique": ["Unique", "Duplicate"],
}
DEFAULT_ANCHORS = ["Output"]


@dataclass
class Tool:
    tool_id: str
    plugin: str
    kind: str
    config: etree._Element | None
    annotation: str = ""
    macro: str = ""
    # Alteryx caches the last-resolved output column list on a tool whenever
    # its schema can't be derived from the tool's own config alone — Input
    # (depends on an external DB/file it validated against) and CrossTab /
    # DynamicRename (depend on actual data VALUES, not just structure). Only
    # present if the workflow was actually run/validated in Designer after
    # its last edit; None otherwise. This is the most reliable schema source
    # available — better than re-deriving it, since Alteryx already resolved
    # it against the real data.
    cached_output_schema: list[str] | None = None
    # name -> the RecordInfo Field's `source` attribute, e.g. CrossTab
    # encodes the actual resolved pivot header value there
    # ("CrossTab:Header:Name:two or more races:Sum:") — nothing else in the
    # XML carries that value. None when cached_output_schema is None.
    cached_output_source: dict[str, str] | None = None

    @property
    def label(self) -> str:
        return f"{self.kind} (#{self.tool_id})"

    def output_anchors(self) -> list[str]:
        return OUTPUT_ANCHORS.get(self.kind, DEFAULT_ANCHORS)


@dataclass
class Edge:
    origin_id: str
    origin_anchor: str
    dest_id: str
    dest_anchor: str


@dataclass
class Workflow:
    name: str
    path: Path
    tools: dict[str, Tool] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)

    # -- graph helpers -------------------------------------------------
    def inputs_for(self, tool_id: str) -> dict[str, list[Edge]]:
        """Incoming edges grouped by the destination anchor."""
        grouped: dict[str, list[Edge]] = defaultdict(list)
        for edge in self.edges:
            if edge.dest_id == tool_id:
                grouped[edge.dest_anchor].append(edge)
        return dict(grouped)

    def downstream(self, tool_id: str) -> list[str]:
        return [e.dest_id for e in self.edges if e.origin_id == tool_id]

    def topological_order(self) -> list[str]:
        """Kahn's algorithm. Cycles shouldn't occur in a valid workflow, but a
        corrupted or macro-heavy file can produce one, so we surface leftovers
        rather than looping forever."""
        indegree: dict[str, int] = {tid: 0 for tid in self.tools}
        for edge in self.edges:
            if edge.dest_id in indegree and edge.origin_id in self.tools:
                indegree[edge.dest_id] += 1

        queue = deque(sorted((t for t, d in indegree.items() if d == 0), key=_numeric_key))
        order: list[str] = []
        while queue:
            node = queue.popleft()
            order.append(node)
            # NOT deduped: two edges from this node into the same downstream
            # tool (e.g. a Filter's True and False anchors both feeding one
            # Union) must decrement that tool's indegree twice, matching the
            # two increments above, or it never reaches zero.
            for child in sorted(self.downstream(node), key=_numeric_key):
                if child in indegree:
                    indegree[child] -= 1
                    if indegree[child] == 0:
                        queue.append(child)

        remaining = [t for t in self.tools if t not in order]
        return order + sorted(remaining, key=_numeric_key)

    def containers_and_orphans(self) -> list[str]:
        connected = {e.origin_id for e in self.edges} | {e.dest_id for e in self.edges}
        return [t for t in self.tools if t not in connected]


def _numeric_key(tool_id: str):
    try:
        return (0, int(tool_id))
    except ValueError:
        return (1, tool_id)


def _read_cached_schema(node: etree._Element) -> tuple[list[str] | None, dict[str, str] | None]:
    meta = node.find("Properties/MetaInfo[@connection='Output']")
    if meta is None:
        meta = node.find("Properties/MetaInfo")  # single-anchor tools sometimes omit the attribute
    if meta is None:
        return None, None
    fields = meta.findall("RecordInfo/Field")
    if not fields:
        return None, None
    names = [f.get("name", "") for f in fields]
    sources = {f.get("name", ""): f.get("source", "") for f in fields}
    return names, sources


def _kind_from_plugin(plugin: str) -> str:
    if not plugin:
        return "Unknown"
    parts = plugin.split(".")
    raw = parts[-1] if parts else plugin
    return KIND_OVERRIDES.get(raw, raw)


def parse_workflow(path: str | Path) -> Workflow:
    path = Path(path)
    tree = etree.parse(str(path))
    root = tree.getroot()

    name_el = root.find(".//Properties/Meta/Name")
    name = (name_el.text or path.stem) if name_el is not None else path.stem
    workflow = Workflow(name=name.strip() or path.stem, path=path)

    # Nodes may be nested inside Containers, so search recursively.
    for node in root.iterfind(".//Node"):
        tool_id = node.get("ToolID")
        if not tool_id:
            continue
        if node.find("ChildNodes") is not None:
            # A Container's own <Node>: a visual grouping wrapper, not a
            # data-flow tool. It never appears in <Connections> itself,
            # so treating it as a normal tool made it show up as a false
            # "blocker" and deflated coverage. Its actual children are
            # still picked up by this same recursive search.
            continue
        gui = node.find("GuiSettings")
        plugin = gui.get("Plugin", "") if gui is not None else ""

        engine = node.find("EngineSettings")
        macro = engine.get("Macro", "") if engine is not None else ""
        kind = _kind_from_plugin(plugin)
        if macro and kind in ("Unknown", ""):
            kind = "Macro"

        if kind in NON_DATA_FLOW_KINDS:
            continue

        # Annotation lives under Properties (Properties/Annotation/...), not
        # directly under Node. A bare recursive ".//" here would also match a
        # Container's descendant tools' annotations; scoping to Properties
        # avoids that while still finding this tool's own annotation.
        annotation_el = node.find("Properties/Annotation/DefaultAnnotationText")
        annotation = (annotation_el.text or "").strip() if annotation_el is not None else ""

        cached_schema, cached_source = _read_cached_schema(node)

        workflow.tools[tool_id] = Tool(
            tool_id=tool_id,
            plugin=plugin,
            kind=kind or "Unknown",
            config=node.find("Properties/Configuration"),
            annotation=annotation,
            macro=macro,
            cached_output_schema=cached_schema,
            cached_output_source=cached_source,
        )

    for conn in root.iterfind(".//Connections/Connection"):
        origin = conn.find("Origin")
        dest = conn.find("Destination")
        if origin is None or dest is None:
            continue
        workflow.edges.append(
            Edge(
                origin_id=origin.get("ToolID", ""),
                origin_anchor=origin.get("Connection", "Output"),
                dest_id=dest.get("ToolID", ""),
                dest_anchor=dest.get("Connection", "Input"),
            )
        )

    return workflow
```

**Non-obvious things this file gets right that a naive rewrite tends to
miss:**

- The topological sort's indegree decrement is **not deduplicated** across
  multiple edges between the same two tools (e.g. a Filter's `True` and
  `False` anchors both feeding into one downstream `Union`). Deduplicating
  the edge list before counting indegree — which looks like a reasonable
  cleanup — under-decrements the downstream tool's indegree and it never
  reaches zero, silently dropping it from the topological order.
- Annotation lookup is scoped to `Properties/Annotation/...`, not a bare
  `.//Annotation/...` — the latter also matches a Container's *descendant*
  tools' annotations when searching from the Container's own node.
- Container `<Node>` elements (identified by having a `ChildNodes` child)
  are skipped, but the recursive `.//Node` search still finds their actual
  children — don't special-case container traversal, the plain recursive
  find already does the right thing once you exclude the container's own
  node.

---

## 4. `alteryx_migrate/expressions.py` — the correctness core, full source

Alteryx's formula language resembles SQL closely enough to be **actively
dangerous**. Every row in this table is a place a naive translation produces
SQL that **runs cleanly and returns the wrong numbers** — the worst class of
bug, because nothing errors and nobody notices until finance asks why the
totals don't match:

| Alteryx | Naive guess | Correct |
|---|---|---|
| `\|\|` | string concat | **logical OR** |
| `Substring(s, 0, 3)` | `SUBSTR(s, 0, 3)` | `SUBSTR(s, 1, 3)` — 0- vs 1-indexed |
| `DateTimeDiff(a, b, "days")` | `DATEDIFF(days, a, b)` | `DATEDIFF(days, b, a)` — arguments reversed |
| `"Active"` | identifier | `'Active'` — string literal (Alteryx uses double quotes for strings, SQL uses single) |
| `!=` | `!=` | `<>` |
| Filter, null predicate | dropped | routed to the **False** anchor, not True |
| `+` | numeric add only | Alteryx overloads it for string concat too — flag, don't guess |

```python
"""Translate Alteryx formula-language expressions into SQL."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _string_literal_end(text: str, start: int) -> int:
    """``text[start]`` is an opening ``'``; return the index just past the
    matching closing quote. A doubled ``''`` inside the literal is an escaped
    quote, not the close. Shared by every pass below so they agree on where a
    string literal ends instead of each hand-rolling its own scanner."""
    i = start + 1
    n = len(text)
    while i < n:
        if text[i] == "'" and i + 1 < n and text[i + 1] == "'":
            i += 2
            continue
        if text[i] == "'":
            return i + 1
        i += 1
    return n


# Alteryx keyword conditional -> SQL CASE. Applied as whole-word swaps.
KEYWORD_MAP = {
    "ENDIF": "END",
    "ELSEIF": "WHEN",
    "IF": "CASE WHEN",
    "AND": "AND",
    "OR": "OR",
    "NOT": "NOT",
    "THEN": "THEN",
    "ELSE": "ELSE",
    "NULL": "NULL",
    "TRUE": "TRUE",
    "FALSE": "FALSE",
    # Alteryx writes IN the same call-shaped way SQL does ("[F] IN (a, b)"),
    # so it needs no rewriting — just registered here so _emit_call's
    # function-call detector doesn't mistake it for an unmapped function.
    "IN": "IN",
}


@dataclass
class TranslationResult:
    sql: str
    warnings: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return self.sql


class ExpressionTranslator:
    """Converts one Alteryx expression to a SQL expression.

    Accumulates warnings rather than raising: a partial translation with a
    flagged line is more useful to a migration engineer than a hard failure.
    """

    def __init__(self, dialect: str = "snowflake", quote_identifiers: bool = False):
        self.dialect = dialect
        self.quote_identifiers = quote_identifiers
        self.warnings: list[str] = []
        self._multi_row: dict[str, str | None] | None = None
        self._multi_row_placeholders: dict[str, str] = {}
        self.functions: dict[str, Callable[[list[str]], str]] = self._build_function_map()

    def translate(self, expression: str, multi_row: dict[str, str | None] | None = None) -> TranslationResult:
        """``multi_row``, when given, is ``{"partition_by": str|None, "order_by":
        str|None}`` — turns ``[Row-1:Field]``/``[Row+2:Field]`` references into
        LAG/LEAD window functions instead of leaving them as a TODO. Only
        MultiRowFormula's emitter passes this; Formula/Filter never should,
        since they don't operate on a row-relative context."""
        self.warnings = []
        self._multi_row = multi_row
        self._multi_row_placeholders = {}
        if expression is None or not expression.strip():
            return TranslationResult("NULL", ["Empty expression; emitted NULL."])

        # Literals must be normalised first: the field pass can emit
        # double-quoted identifiers, which the literal pass would otherwise
        # mistake for strings and rewrite into single quotes.
        text = self._normalise_literals(expression)
        text = self._normalise_fields(text)
        text = self._normalise_operators(text)
        text = self._rewrite_calls(text)
        text = self._apply_keywords(text)
        text = _collapse_whitespace(text)
        # LAG/LEAD window-function SQL injected by _multi_row_field_ref is
        # substituted back in only now, after every other pass has already
        # run — those passes operate on Alteryx expression syntax, and would
        # otherwise "helpfully" re-parse the already-final SQL (e.g. treating
        # a bare LAG( as an unrecognised function call).
        for placeholder, resolved_sql in self._multi_row_placeholders.items():
            text = text.replace(placeholder, resolved_sql)
        return TranslationResult(text.strip(), list(self.warnings))

    # ------------------------------------------------------------------
    # lexical passes
    # ------------------------------------------------------------------
    def _normalise_fields(self, text: str) -> str:
        """``[Field]`` -> identifier. Flags multi-row and multi-field syntax.
        Skips single-quoted regions so a literal like ``'[not a field]'``
        survives untouched."""
        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] == "'":
                end = _string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            if text[i] == "[":
                close = text.find("]", i)
                if close != -1:
                    out.append(self._field_ref(text[i + 1 : close]))
                    i = close + 1
                    continue
            out.append(text[i])
            i += 1
        return "".join(out)

    _ROW_OFFSET_RE = re.compile(r"^Row([+-]\d+)$", re.I)

    def _field_ref(self, inner: str) -> str:
        if ":" in inner:
            return self._multi_row_field_ref(inner)
        return self._plain_field_ref(inner)

    def _plain_field_ref(self, inner: str) -> str:
        if inner.startswith("_Current") or inner.startswith("_"):
            self.warnings.append(f"Special field '[{inner}]' left as-is for review.")
        if self.quote_identifiers:
            return '"' + inner.replace('"', '""') + '"'
        if not IDENT_RE.fullmatch(inner):
            # spaces or punctuation in the name force quoting regardless
            return '"' + inner.replace('"', '""') + '"'
        return inner

    def _multi_row_field_ref(self, inner: str) -> str:
        """``[Row-1:Field]`` / ``[Row+2:Field]`` -> LAG/LEAD, when a
        MultiRowFormula emitter has supplied partition/order context via
        translate(multi_row=...). Falls back to the old TODO placeholder
        otherwise (e.g. this syntax turning up in a plain Formula/Filter)."""
        row_part, _, field = inner.partition(":")
        match = self._ROW_OFFSET_RE.match(row_part.strip())
        if not match or self._multi_row is None:
            self.warnings.append(
                f"Multi-row reference '[{inner}]' has no scalar SQL equivalent; "
                "needs a window function (LAG/LEAD) written by hand."
            )
            return f"/* TODO multi-row: [{inner}] */ NULL"

        offset = int(match.group(1))
        field_sql = self._plain_field_ref(field.strip())
        fn = "LAG" if offset < 0 else "LEAD"
        partition = self._multi_row.get("partition_by")
        order_by = self._multi_row.get("order_by")
        if not order_by:
            order_by = "1"
            self.warnings.append(
                f"No deterministic row order was given for '[{inner}]'; used a placeholder "
                "ORDER BY. Alteryx used physical stream order (usually whatever the "
                "upstream Sort tool produced) — replace with the real ordering column(s)."
            )
        partition_clause = f"PARTITION BY {partition} " if partition else ""
        resolved_sql = f"{fn}({field_sql}, {abs(offset)}) OVER ({partition_clause}ORDER BY {order_by})"

        # Returned as an opaque placeholder, not the SQL itself: later passes
        # (_rewrite_calls, _apply_keywords) still have to run on the rest of
        # the expression and would otherwise mistake "LAG(" for an Alteryx
        # function call. translate() substitutes the real SQL back in last.
        placeholder = f"__MULTIROW_{len(self._multi_row_placeholders)}__"
        self._multi_row_placeholders[placeholder] = resolved_sql
        return placeholder

    def _normalise_literals(self, text: str) -> str:
        """Double-quoted Alteryx strings -> single-quoted SQL strings."""
        out: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == '"':
                j = i + 1
                buf: list[str] = []
                while j < len(text):
                    if text[j] == "\\" and j + 1 < len(text):
                        buf.append(text[j + 1])
                        j += 2
                        continue
                    if text[j] == '"':
                        break
                    buf.append(text[j])
                    j += 1
                literal = "".join(buf).replace("'", "''")
                out.append(f"'{literal}'")
                i = j + 1
            elif ch == "'":
                j = i + 1
                while j < len(text) and text[j] != "'":
                    j += 1
                out.append(text[i : j + 1])
                i = j + 1
            else:
                out.append(ch)
                i += 1
        return "".join(out)

    def _normalise_operators(self, text: str) -> str:
        """Operator fixups, skipping over string literals."""
        out: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            if text.startswith("!=", i):
                out.append("<>")
                i += 2
                continue
            if text.startswith("||", i):
                # Alteryx: logical OR. Mistranslating this as concat is the
                # single most common silent migration bug.
                out.append(" OR ")
                i += 2
                continue
            if text.startswith("&&", i):
                out.append(" AND ")
                i += 2
                continue
            if ch == "!" and not text.startswith("!=", i):
                out.append(" NOT ")
                i += 1
                continue
            out.append(ch)
            i += 1
        result = "".join(out)
        if "+" in result:
            self.warnings.append(
                "Expression uses '+'. Alteryx overloads it for string concatenation; "
                "verify whether this should be '||' in SQL."
            )
        return result

    # ------------------------------------------------------------------
    # function rewriting
    # ------------------------------------------------------------------
    def _rewrite_calls(self, text: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue

            match = IDENT_RE.match(text, i)
            if match:
                name = match.group()
                k = match.end()
                while k < len(text) and text[k].isspace():
                    k += 1
                if k < len(text) and text[k] == "(":
                    close = self._match_paren(text, k)
                    if close == -1:
                        self.warnings.append(f"Unbalanced parentheses near '{name}('.")
                        out.append(text[i:])
                        break
                    raw_args = self._split_args(text[k + 1 : close])
                    args = [self._rewrite_calls(a).strip() for a in raw_args]
                    out.append(self._emit_call(name, args))
                    i = close + 1
                    continue
                out.append(name)
                i = match.end()
                continue

            out.append(ch)
            i += 1
        return "".join(out)

    def _emit_call(self, name: str, args: list[str]) -> str:
        handler = self.functions.get(name.lower())
        if handler is None:
            if name.upper() in KEYWORD_MAP:
                return f"{name}({', '.join(args)})"
            self.warnings.append(
                f"Unmapped function '{name}' passed through unchanged; confirm it "
                f"exists in {self.dialect} with the same semantics."
            )
            return f"{name}({', '.join(args)})"
        try:
            return handler(args)
        except (IndexError, ValueError) as exc:
            self.warnings.append(f"Could not translate '{name}': {exc}")
            return f"{name}({', '.join(args)})"

    @staticmethod
    def _match_paren(text: str, start: int) -> int:
        depth = 0
        i = start
        while i < len(text):
            ch = text[i]
            if ch == "'":
                i = _string_literal_end(text, i) - 1
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    @staticmethod
    def _split_args(text: str) -> list[str]:
        args: list[str] = []
        depth = 0
        current: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _string_literal_end(text, i)
                current.append(text[i:end])
                i = end
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                args.append("".join(current))
                current = []
                i += 1
                continue
            current.append(ch)
            i += 1
        if current or args:
            args.append("".join(current))
        return [a for a in args] if args else []

    _KEYWORD_RE = re.compile(r"\b(?:ENDIF|ELSEIF|IF|THEN|ELSE|AND|OR|NOT)\b", re.I)

    def _apply_keywords(self, text: str) -> str:
        """Rewrite bare keywords, skipping string literals so data containing
        whole words like "and"/"if" isn't corrupted (previous 'and' -> 'AND',
        or worse 'if' -> 'CASE WHEN', silently mangled literal text)."""
        def repl(match: re.Match) -> str:
            word = match.group()
            mapped = KEYWORD_MAP.get(word.upper())
            return mapped if mapped else word

        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] == "'":
                end = _string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            j = i
            while j < len(text) and text[j] != "'":
                j += 1
            out.append(self._KEYWORD_RE.sub(repl, text[i:j]))
            i = j
        return "".join(out)

    # ------------------------------------------------------------------
    # function map
    # ------------------------------------------------------------------
    def _unit(self, arg: str) -> str:
        """Alteryx passes date units as strings; SQL wants a bare keyword."""
        return arg.strip().strip("'").strip('"')

    def _build_function_map(self) -> dict[str, Callable[[list[str]], str]]:
        portable = self._portable_functions()
        dialect_specific = (
            self._oracle_functions() if self.dialect == "oracle" else self._snowflake_functions()
        )
        return {**portable, **dialect_specific}

    def _portable_functions(self) -> dict[str, Callable[[list[str]], str]]:
        """Functions whose SQL is identical across every supported dialect."""
        def simple(sql_name: str) -> Callable[[list[str]], str]:
            return lambda a: f"{sql_name}({', '.join(a)})"

        def iif(a: list[str]) -> str:
            if len(a) < 3:
                raise ValueError("IIF expects 3 arguments")
            return f"CASE WHEN {a[0]} THEN {a[1]} ELSE {a[2]} END"

        def substring(a: list[str]) -> str:
            # Alteryx is 0-indexed, SQL is 1-indexed.
            start = a[1].strip()
            try:
                shifted = str(int(start) + 1)
            except ValueError:
                shifted = f"({start}) + 1"
            if len(a) >= 3:
                return f"SUBSTR({a[0]}, {shifted}, {a[2]})"
            return f"SUBSTR({a[0]}, {shifted})"

        def date_format(a: list[str]) -> str:
            self.warnings.append(
                "DateTimeFormat/Parse format strings differ between Alteryx and SQL "
                "(%Y-%m-%d vs YYYY-MM-DD). Verify the format mask."
            )
            return f"TO_CHAR({a[0]}, {a[1]})"

        def date_parse(a: list[str]) -> str:
            self.warnings.append(
                "DateTimeFormat/Parse format strings differ between Alteryx and SQL. "
                "Verify the format mask."
            )
            return f"TO_TIMESTAMP({a[0]}, {a[1]})"

        return {
            "iif": iif,
            "isnull": lambda a: f"({a[0]} IS NULL)",
            "isempty": lambda a: f"(COALESCE({a[0]}, '') = '')",
            "null": lambda a: "NULL",
            "coalesce": simple("COALESCE"),
            "trim": simple("TRIM"),
            "trimleft": simple("LTRIM"),
            "trimright": simple("RTRIM"),
            "uppercase": simple("UPPER"),
            "lowercase": simple("LOWER"),
            "titlecase": simple("INITCAP"),
            "length": simple("LENGTH"),
            "substring": substring,
            "replace": simple("REPLACE"),
            "replacechar": simple("TRANSLATE"),
            "padleft": simple("LPAD"),
            "padright": simple("RPAD"),
            "regex_replace": simple("REGEXP_REPLACE"),
            "abs": simple("ABS"),
            "round": simple("ROUND"),
            "ceil": simple("CEIL"),
            "floor": simple("FLOOR"),
            "exp": simple("EXP"),
            "log": simple("LN"),
            "log10": simple("LOG"),
            "sqrt": simple("SQRT"),
            "pow": simple("POWER"),
            "mod": simple("MOD"),
            "max": simple("GREATEST"),
            "min": simple("LEAST"),
            "todate": simple("TO_DATE"),
            "todatetime": simple("TO_TIMESTAMP"),
            "datetimetoday": lambda a: "CURRENT_DATE",
            "datetimenow": lambda a: "CURRENT_TIMESTAMP",
            "datetimeformat": date_format,
            "datetimeparse": date_parse,
        }

    def _no_dialect_equivalent(self, display_name: str, hint: str) -> Callable[[list[str]], str]:
        """For functions with no clean built-in in this dialect: keep the SQL
        running end-to-end with a visible TODO, same philosophy as an
        unsupported tool falling through to a flagged pass-through CTE."""
        def handler(a: list[str]) -> str:
            self.warnings.append(f"{display_name} has no built-in {self.dialect} equivalent. {hint}")
            return f"{display_name}({', '.join(a)}) /* TODO: no {self.dialect} equivalent */"
        return handler

    def _snowflake_functions(self) -> dict[str, Callable[[list[str]], str]]:
        def simple(sql_name: str) -> Callable[[list[str]], str]:
            return lambda a: f"{sql_name}({', '.join(a)})"

        def find_string(a: list[str]) -> str:
            self.warnings.append(
                "FindString is 0-indexed and returns -1 when absent; "
                "POSITION is 1-indexed and returns 0. Offset applied."
            )
            return f"(POSITION({a[1]} IN {a[0]}) - 1)"

        def datetime_diff(a: list[str]) -> str:
            # Alteryx: DateTimeDiff(dt1, dt2, unit) == dt1 - dt2
            # SQL:     DATEDIFF(unit, start, end)   == end - start
            return f"DATEDIFF({self._unit(a[2])}, {a[1]}, {a[0]})"

        def datetime_add(a: list[str]) -> str:
            return f"DATEADD({self._unit(a[2])}, {a[1]}, {a[0]})"

        def datetime_trim(a: list[str]) -> str:
            return f"DATE_TRUNC({self._unit(a[1])}, {a[0]})"

        return {
            "left": simple("LEFT"),
            "right": simple("RIGHT"),
            "contains": simple("CONTAINS"),
            "startswith": simple("STARTSWITH"),
            "endswith": simple("ENDSWITH"),
            "findstring": find_string,
            "reversestring": simple("REVERSE"),
            "md5_ascii": simple("MD5"),
            "md5_unicode": simple("MD5"),
            "regex_match": lambda a: f"RLIKE({a[0]}, {a[1]})",
            "tonumber": simple("TRY_TO_DOUBLE"),
            "tostring": lambda a: f"TO_VARCHAR({a[0]})",
            "datetimediff": datetime_diff,
            "datetimeadd": datetime_add,
            "datetimetrim": datetime_trim,
            "datetimeyear": lambda a: f"YEAR({a[0]})",
            "datetimemonth": lambda a: f"MONTH({a[0]})",
            "datetimeday": lambda a: f"DAY({a[0]})",
        }

    # Oracle TRUNC(date, fmt) format models, keyed by the same unit strings
    # Alteryx passes to DateTimeTrim ("day", "month", ...).
    _ORACLE_TRUNC_FORMATS = {
        "year": "YYYY", "years": "YYYY",
        "month": "MM", "months": "MM",
        "week": "IW", "weeks": "IW",
        "day": "DD", "days": "DD",
        "hour": "HH24", "hours": "HH24",
        "minute": "MI", "minutes": "MI",
    }

    def _oracle_functions(self) -> dict[str, Callable[[list[str]], str]]:
        def left(a: list[str]) -> str:
            # Oracle has no LEFT(); first n chars is SUBSTR(str, 1, n).
            return f"SUBSTR({a[0]}, 1, {a[1]})"

        def right(a: list[str]) -> str:
            # Oracle has no RIGHT(); a negative start counts from the end.
            return f"SUBSTR({a[0]}, -({a[1]}))"

        def find_string(a: list[str]) -> str:
            self.warnings.append(
                "FindString is 0-indexed and returns -1 when absent; "
                "Oracle's INSTR is 1-indexed and returns 0. Offset applied."
            )
            return f"(INSTR({a[0]}, {a[1]}) - 1)"

        def regex_match(a: list[str]) -> str:
            self.warnings.append(
                "REGEXP_LIKE is a boolean condition in Oracle (pre-23c), valid in "
                "WHERE/CASE WHEN but not as a plain SELECT column value. Verify the "
                "context this is used in."
            )
            return f"REGEXP_LIKE({a[0]}, {a[1]})"

        def to_number(a: list[str]) -> str:
            self.warnings.append(
                "TO_NUMBER(... DEFAULT NULL ON CONVERSION ERROR) requires Oracle "
                "12.2+; on older versions use a manual NVL/exception wrapper."
            )
            return f"TO_NUMBER({a[0]} DEFAULT NULL ON CONVERSION ERROR)"

        def datetime_diff(a: list[str]) -> str:
            # Alteryx: DateTimeDiff(dt1, dt2, unit) == dt1 - dt2. Oracle has no
            # DATEDIFF; DATE subtraction already yields days, so other units
            # are built from that.
            dt1, dt2, unit = a[0], a[1], self._unit(a[2]).lower()
            templates = {
                "day": "({0} - {1})", "days": "({0} - {1})",
                "hour": "(({0} - {1}) * 24)", "hours": "(({0} - {1}) * 24)",
                "minute": "(({0} - {1}) * 1440)", "minutes": "(({0} - {1}) * 1440)",
                "second": "(({0} - {1}) * 86400)", "seconds": "(({0} - {1}) * 86400)",
                "month": "MONTHS_BETWEEN({0}, {1})", "months": "MONTHS_BETWEEN({0}, {1})",
                "year": "(MONTHS_BETWEEN({0}, {1}) / 12)", "years": "(MONTHS_BETWEEN({0}, {1}) / 12)",
            }
            if unit not in templates:
                self.warnings.append(f"DateTimeDiff unit '{unit}' has no Oracle mapping; verify by hand.")
                return f"/* TODO unit={unit} */ ({dt1} - {dt2})"
            return templates[unit].format(dt1, dt2)

        def datetime_add(a: list[str]) -> str:
            date, n, unit = a[0], a[1], self._unit(a[2]).lower()
            templates = {
                "day": "({0} + ({1}))", "days": "({0} + ({1}))",
                "hour": "({0} + (({1}) / 24))", "hours": "({0} + (({1}) / 24))",
                "minute": "({0} + (({1}) / 1440))", "minutes": "({0} + (({1}) / 1440))",
                "second": "({0} + (({1}) / 86400))", "seconds": "({0} + (({1}) / 86400))",
                "month": "ADD_MONTHS({0}, {1})", "months": "ADD_MONTHS({0}, {1})",
                "year": "ADD_MONTHS({0}, ({1}) * 12)", "years": "ADD_MONTHS({0}, ({1}) * 12)",
            }
            if unit not in templates:
                self.warnings.append(f"DateTimeAdd unit '{unit}' has no Oracle mapping; verify by hand.")
                return f"/* TODO unit={unit} */ ({date} + ({n}))"
            return templates[unit].format(date, n)

        def datetime_trim(a: list[str]) -> str:
            date, unit = a[0], self._unit(a[1]).lower()
            fmt = self._ORACLE_TRUNC_FORMATS.get(unit)
            if fmt is None:
                self.warnings.append(f"DateTimeTrim unit '{unit}' has no Oracle TRUNC mapping; truncated to day.")
                return f"TRUNC({date})"
            return f"TRUNC({date}, '{fmt}')"

        return {
            "left": left,
            "right": right,
            "contains": lambda a: f"(INSTR({a[0]}, {a[1]}) > 0)",
            "startswith": lambda a: f"(INSTR({a[0]}, {a[1]}) = 1)",
            "endswith": lambda a: f"(SUBSTR({a[0]}, -LENGTH({a[1]})) = {a[1]})",
            "findstring": find_string,
            "reversestring": self._no_dialect_equivalent(
                "ReverseString", "Write a small PL/SQL function (e.g. using MODEL or recursion)."
            ),
            "md5_ascii": self._no_dialect_equivalent(
                "MD5", "Use DBMS_CRYPTO.HASH(UTL_RAW.CAST_TO_RAW(x), 2) and convert the RAW to hex."
            ),
            "md5_unicode": self._no_dialect_equivalent(
                "MD5", "Use DBMS_CRYPTO.HASH(UTL_RAW.CAST_TO_RAW(x), 2) and convert the RAW to hex."
            ),
            "regex_match": regex_match,
            "tonumber": to_number,
            "tostring": lambda a: f"TO_CHAR({a[0]})",
            "datetimediff": datetime_diff,
            "datetimeadd": datetime_add,
            "datetimetrim": datetime_trim,
            "datetimeyear": lambda a: f"EXTRACT(YEAR FROM {a[0]})",
            "datetimemonth": lambda a: f"EXTRACT(MONTH FROM {a[0]})",
            "datetimeday": lambda a: f"EXTRACT(DAY FROM {a[0]})",
        }


def _collapse_whitespace(text: str) -> str:
    """Collapse runs of whitespace outside of string literals.
    Padding inside a literal ('A  B') is data, so it must survive."""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            end = _string_literal_end(text, i)
            out.append(text[i:end])
            i = end
            continue
        if ch.isspace():
            out.append(" ")
            while i < len(text) and text[i].isspace():
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)
```

**Pipeline order is load-bearing** — `translate()` runs passes in this exact
sequence and each one depends on the last: literals first (so the field pass
doesn't mistake a quoted string for a field reference), then fields (so
function-name matching doesn't trip over `[Field]` brackets), then operators,
then function calls (which recursively re-invoke earlier passes on each
argument), then keywords, then whitespace collapse, then finally the
multi-row placeholder substitution — which must be *last* because everything
before it operates on Alteryx syntax and would corrupt already-final SQL if
it ran earlier.

---

## 5. Schema awareness — why it exists and how it works

A tool like Formula can **overwrite an existing field**. Naively that becomes
`SELECT *, expr AS Amount FROM ...` — which, if `Amount` already existed
upstream, is a duplicate-column error. Solving this properly requires
knowing the upstream column list, which the raw XML mostly doesn't give you
directly. Two mechanisms make it tractable:

1. **Structural inference.** Several tools fully determine their own output
   schema from their own config, independent of whether upstream is known:
   `Select` (explicit field list), `Summarize` (group-by + aggregate
   aliases), `TextInput` (explicit field list). Once one of these appears in
   a chain, every schema-aware tool downstream of it benefits — propagated
   through pass-through tools (`Filter`, `Sort`, `Sample`, `Unique`)
   automatically via a shared helper (`_propagate_schema`).
2. **Alteryx's own cache.** `Properties/MetaInfo/RecordInfo` (§1.2) — present
   only if the workflow was run/validated in Designer after its last edit,
   but authoritative when present, since Alteryx already resolved it against
   real data. This is what makes CrossTab and DynamicRename possible **at
   all** (§6) — the pivot header values / rename mapping are pure runtime
   data with zero structural signal otherwise.

`EmitContext.known_schema: dict[cte_name/var_name -> list[str]]` is the
running state. `EmitContext.schema_for(name)` returns `None` for "unknown",
never an empty list for "known and empty" — every caller must check with
`.get()`/`is None`, not just truthiness.

**The core helper every field-adding emitter routes through:**

```python
def _add_or_overwrite_column(ctx: EmitContext, src: str, target: str, expr_sql: str) -> tuple[str, list[str] | None]:
    """Build a SELECT that adds/overwrites `target` with `expr_sql`.

    Uses an explicit column list (dialect-portable, no duplicate-column
    risk) when the upstream schema is known; falls back to the old
    'SELECT *, expr AS target' shape — which silently duplicates `target`
    if it already existed upstream — when it isn't. Returns (sql_body,
    new_schema_or_None) so the caller can chain it forward.
    """
    schema = ctx.schema_for(src)
    if schema is not None:
        other_cols = [c for c in schema if c != target]
        prefix = ",\n        ".join(_quote_alias(c) for c in other_cols)
        prefix = f"{prefix},\n        " if other_cols else ""
        body = f"    SELECT\n        {prefix}{expr_sql} AS {_quote_alias(target)}\n    FROM {src}"
        return body, other_cols + [target]
    return f"    SELECT\n        *,\n        {expr_sql} AS {_quote_alias(target)}\n    FROM {src}", None
```

Every emitter that adds/overwrites one field (Formula, MultiRowFormula,
MultiFieldFormula, Text To Columns, DateTime, RegEx Replace, Running Total)
calls this, checks whether `new_schema` came back `None`, and if so raises a
**review** issue explaining the exact duplicate-column risk — never silently
guesses.

**On the Snowpark side this whole problem class structurally doesn't exist**
for most tools: `.with_column(name, expr)` replaces an existing column of
the same name in place, unlike raw SQL's `SELECT *, expr AS name`. Schema
tracking there is still done (for Join's column-collision handling and
CrossTab/DynamicRename's cached-schema resolution), but the
"Formula-overwrites-a-field" bug class specifically doesn't apply.

---

## 6. `alteryx_migrate/emitters.py` — full source (SQL target)

This is the largest and most detail-heavy file: one function per Alteryx
tool kind, each verified against real Alteryx XML (either from public
sample workflows or from documented Alteryx behavior, called out per-tool
below where the distinction matters).

```python
"""Turn each Alteryx tool into one or more SQL CTEs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePath

from .expressions import ExpressionTranslator
from .parser import Tool, Workflow

AGG_MAP = {
    "sum": "SUM({field})",
    "count": "COUNT({field})",
    "countdistinct": "COUNT(DISTINCT {field})",
    "countnonnull": "COUNT({field})",
    "countnull": "SUM(CASE WHEN {field} IS NULL THEN 1 ELSE 0 END)",
    "avg": "AVG({field})",
    "min": "MIN({field})",
    "max": "MAX({field})",
    "first": "MIN({field})",
    "last": "MAX({field})",
    "stddev": "STDDEV({field})",
    "var": "VARIANCE({field})",
    "median": "MEDIAN({field})",
    "concat": "LISTAGG({field}, ', ')",
}


@dataclass
class Issue:
    tool: str
    severity: str  # "blocker" | "review" | "info"
    message: str


@dataclass
class EmitContext:
    workflow: Workflow
    translator: ExpressionTranslator
    issues: list[Issue] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    needs_recursive_with: bool = False
    known_schema: dict[str, list[str]] = field(default_factory=dict)

    def flag(self, tool: Tool, severity: str, message: str) -> None:
        self.issues.append(Issue(tool=tool.label, severity=severity, message=message))

    def schema_for(self, cte: str | None) -> list[str] | None:
        return self.known_schema.get(cte) if cte else None


def cte_name(tool: Tool, anchor: str = "Output") -> str:
    base = f"t{tool.tool_id}_{_slug(tool.kind)}"
    if anchor and anchor.lower() not in ("output", ""):
        return f"{base}_{_slug(anchor)}"
    return base


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_") or "x"


_BARE_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def _quote_alias(name: str) -> str:
    """Wrap a column alias in double quotes when it isn't a bare identifier
    (spaces, punctuation) — ``AS Start Range`` is invalid SQL, ``AS "Start
    Range"`` isn't. ALSO used for plain field references, not just aliases —
    a source field name that's a bare numeral (real example: some workflows
    literally name columns "1", "2") is a valid Alteryx field name but an
    unquoted numeral in SQL is a literal, not a column reference."""
    if not name or not _BARE_IDENT_RE.match(name):
        return '"' + name.replace('"', '""') + '"'
    return name


def _propagate_schema(ctx: EmitContext, src: str, dest: str) -> None:
    """For emitters that don't change the column set (Sort, Sample, a
    Filter branch, ...): carry the known schema forward."""
    schema = ctx.schema_for(src)
    if schema is not None:
        ctx.known_schema[dest] = schema


def _add_or_overwrite_column(ctx: EmitContext, src: str, target: str, expr_sql: str) -> tuple[str, list[str] | None]:
    schema = ctx.schema_for(src)
    if schema is not None:
        other_cols = [c for c in schema if c != target]
        prefix = ",\n        ".join(_quote_alias(c) for c in other_cols)
        prefix = f"{prefix},\n        " if other_cols else ""
        body = f"    SELECT\n        {prefix}{expr_sql} AS {_quote_alias(target)}\n    FROM {src}"
        return body, other_cols + [target]
    return f"    SELECT\n        *,\n        {expr_sql} AS {_quote_alias(target)}\n    FROM {src}", None


def _attr_flag(config, xpath: str, default: bool = False) -> bool:
    """Alteryx often stores a boolean as an empty element with a value
    attribute (``<UpdateField value="False"/>``), not text content."""
    if config is None:
        return default
    el = config.find(xpath)
    if el is None:
        return default
    return (el.get("value", str(default)) or str(default)).lower() == "true"


def _attr(config, xpath: str, attr: str = "value", default: str = "") -> str:
    if config is None:
        return default
    el = config.find(xpath)
    if el is None:
        return default
    return el.get(attr, default) or default


def _text(config, xpath: str, default: str = "") -> str:
    if config is None:
        return default
    el = config.find(xpath)
    if el is None:
        return default
    return (el.text or default).strip()
```

The rest of the file is one section per tool. Each is listed below with its
**exact verified XML shape** and the emitter function. Where a tool's XML
was confirmed against a real downloaded workflow (not just general Alteryx
documentation), that's called out explicitly — it matters, because a config
shape guessed from documentation alone has burned this project before (see
§6.x notes on Filter's Simple mode and MultiRowFormula for two real
examples of "the documented shape and the real shape disagree").

### 6.1 Input / TextInput / Select

```python
FILE_EXT_RE = re.compile(
    r"\.(csv|txt|tsv|xlsx?|xlsm|yxdb|json|xml|parquet|avro|mdb|accdb|sas7bdat|dbf|zip|gz)$",
    re.I,
)
TABLE_RE = re.compile(r"[A-Za-z_][\w$]*(\.[A-Za-z_][\w$]*){0,3}$")


def _classify_source(raw: str) -> tuple[str, str]:
    """Return (kind, value) where kind is 'query', 'table', or 'file'.
    Alteryx stores DB inputs as ``connection_string|||SELECT ...`` and file
    inputs as a path. A dotted three-part table name has a 'suffix' as far as
    pathlib is concerned, so extension matching has to come first."""
    if "|||" in raw:
        tail = raw.split("|||", 1)[1].strip()
        if tail:
            return ("query", tail)
    if re.search(r"[\\/]", raw) or FILE_EXT_RE.search(raw):
        return ("file", raw)
    if TABLE_RE.fullmatch(raw.strip()):
        return ("table", raw.strip())
    return ("file", raw)


def emit_input(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    config = tool.config
    raw = _text(config, "File") or tool.annotation or "UNKNOWN_SOURCE"
    kind, value = _classify_source(raw)

    if kind == "table":
        ctx.sources.append(value)
        body = f"    SELECT * FROM {value}"
    elif kind == "query":
        ctx.sources.append(f"(inline query) {value[:80]}")
        ctx.flag(tool, "info", "Input carried an inline SQL query; embedded as a subquery.")
        indented = "\n".join("    " + line for line in value.splitlines())
        body = f"    SELECT * FROM (\n{indented}\n    )"
    else:
        basename = re.split(r"[\\/]", value)[-1]  # Windows paths need explicit splitting
        table = _slug(basename.rsplit(".", 1)[0]).upper()
        ctx.sources.append(f"{value}  ->  needs landing table (suggested: RAW.{table})")
        ctx.flag(tool, "review",
            f"File input '{value}' has no warehouse equivalent. Land it as a table "
            f"(suggested RAW.{table}) or point at the system of record.")
        body = f"    -- SOURCE FILE: {value}\n    SELECT * FROM RAW.{table}"
    return [(cte_name(tool), body)]
```

**XML config shape (`Input`):** `<File>path or conn|||SELECT ...</File>` (a
DB input is `connection_string|||SELECT ... FROM ...`; a file input is a
bare path).

```python
def emit_text_input(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    config = tool.config
    fields = [f.get("name", "") for f in config.iterfind(".//Field")] if config is not None else []
    rows = []
    for record in (config.iterfind(".//r") if config is not None else []):
        values = [(c.text or "").replace("'", "''") for c in record.iterfind("c")]
        rows.append("(" + ", ".join(f"'{v}'" for v in values) + ")")
    if not rows:
        ctx.flag(tool, "review", "Text Input had no readable rows; emitted empty CTE.")
        return [(cte_name(tool), "    SELECT NULL AS placeholder WHERE FALSE")]
    col_names = [f or f"col{i}" for i, f in enumerate(fields)]
    cols = ", ".join(col_names)
    name = cte_name(tool)
    ctx.known_schema[name] = col_names  # TextInput always fully determines its own schema
    body = f"    SELECT * FROM (VALUES\n        " + ",\n        ".join(rows) + f"\n    ) AS v({cols})"
    return [(name, body)]
```

**XML config shape (`TextInput`):** `<Fields><Field name="X"/>...</Fields>`
+ `<Data><r><c>val1</c><c>val2</c></r>...</Data>` (one `<r>` per row, one
`<c>` per column, positional — matches `Fields` order).

```python
def emit_select(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    projections: list[str] = []
    output_names: list[str] = []
    dropped: list[str] = []
    has_wildcard_keep = False

    for sf in (config.iterfind(".//SelectField") if config is not None else []):
        field_name = sf.get("field", "")
        selected = (sf.get("selected", "True") or "True").lower() == "true"
        rename = sf.get("rename")
        if field_name.startswith("*Unknown"):
            has_wildcard_keep = selected
            continue
        if not selected:
            dropped.append(field_name)
            continue
        if rename and rename != field_name:
            projections.append(f"{_quote_alias(field_name)} AS {_quote_alias(rename)}")
            output_names.append(rename)
        else:
            projections.append(_quote_alias(field_name))
            output_names.append(field_name)

    cte = cte_name(tool)
    if not projections:
        ctx.flag(tool, "review", "Select tool kept no explicit fields; emitted SELECT *.")
        return [(cte, f"    SELECT * FROM {src}")]

    if has_wildcard_keep:
        ctx.flag(tool, "review",
            "Select keeps unknown/dynamic fields (*Unknown). SQL cannot express "
            "'everything else'; explicit column list emitted instead.")
    if dropped:
        ctx.flag(tool, "info", f"Dropped {len(dropped)} field(s): {', '.join(dropped[:8])}"
                 + (" ..." if len(dropped) > 8 else ""))

    if not has_wildcard_keep:
        ctx.known_schema[cte] = output_names  # Select always fully determines its own schema

    cols = ",\n        ".join(projections)
    return [(cte, f"    SELECT\n        {cols}\n    FROM {src}")]
```

**XML config shape (`Select`):**
`<SelectFields><SelectField field="ID" selected="True"/><SelectField field="Amount" selected="True" rename="Amt"/>...<SelectField field="*Unknown" selected="True"/></SelectFields>`.
`*Unknown` is the special entry controlling whether dynamically-arriving
fields (not explicitly named) are kept or dropped — SQL cannot express
"everything else," so this always forces an explicit column list and a
flagged review note.

### 6.2 Filter — the null-routing and Simple-mode traps

```python
_LEADING_ZERO_NUMERAL_RE = re.compile(r"^0\d+$")


def _quote_ambiguous_operand(operand: str) -> str:
    """Alteryx's Simple-Filter Operand is written as a bare token regardless
    of the field's real type. A leading-zero numeral (e.g. "095", a
    zero-padded FIPS/zip code) can never be a genuine number — treating it
    as one is a silent type mismatch in SQL and a hard SyntaxError in
    Python/Snowpark. Quote that specific case as a string; leave every other
    operand exactly as Alteryx wrote it."""
    if _LEADING_ZERO_NUMERAL_RE.match(operand.strip()):
        return f'"{operand}"'
    return operand


# Alteryx's Simple-Filter mode has unary operators — IsNull/IsNotNull take
# no right-hand operand at all (confirmed against a real downloaded
# workflow: <Operator>IsNotNull</Operator> with an empty <Operand/>).
_SIMPLE_FILTER_UNARY_OPERATORS = {
    "isnull": "IsNull([{field}])",
    "isnotnull": "!IsNull([{field}])",
}


def _build_simple_filter_expression(field_name: str, operator: str, operand: str) -> str:
    key = operator.strip().lower()
    if key in _SIMPLE_FILTER_UNARY_OPERATORS:
        return _SIMPLE_FILTER_UNARY_OPERATORS[key].format(field=field_name)
    return f"[{field_name}] {operator} {_quote_ambiguous_operand(operand)}"


def emit_filter(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "Custom")
    if mode.lower() == "simple":
        # REAL schema (not the naively-guessed flat shape): Field/Operator/
        # Operand are nested under <Simple> (Operand itself one level deeper,
        # under <Simple><Operands>), not flat under <Configuration>.
        field_name = _text(config, "Simple/Field")
        operator = _text(config, "Simple/Operator", "=")
        operand = _text(config, "Simple/Operands/Operand")
        expression = _build_simple_filter_expression(field_name, operator, operand)
    else:
        expression = _text(config, "Expression")

    result = ctx.translator.translate(expression)
    for warning in result.warnings:
        ctx.flag(tool, "review", warning)

    predicate = result.sql
    true_name = cte_name(tool, "True")
    false_name = cte_name(tool, "False")
    true_body = f"    SELECT * FROM {src}\n    WHERE {predicate}"
    # Alteryx sends NULL-predicate rows to the False anchor, not True.
    false_body = f"    SELECT * FROM {src}\n    WHERE NOT COALESCE({predicate}, FALSE)"
    _propagate_schema(ctx, src, true_name)
    _propagate_schema(ctx, src, false_name)
    return [(true_name, true_body), (false_name, false_body)]
```

**XML config shape — Custom mode:** `<Mode>Custom</Mode><Expression>[Field] &gt; 100</Expression>`.

**XML config shape — Simple mode (verified against a real file):**
```xml
<Mode>Simple</Mode>
<Simple>
  <Operator>&lt;</Operator>
  <Field>Distance</Field>
  <Operands><Operand>400000</Operand></Operands>
</Simple>
```
For `IsNull`/`IsNotNull` specifically, `<Operand/>` is present but **empty**
— building a binary comparison unconditionally (the naive approach)
produces `[Field] IsNotNull`, which is not valid Alteryx expression syntax
at all, so it passes through **completely untranslated** with no error.
Output anchors: **`True`** and **`False`** are the two output anchors for
every Filter (registered in `parser.py`'s `OUTPUT_ANCHORS`).

### 6.3 Formula / MultiRowFormula / MultiFieldFormula / Generate Rows

```python
def emit_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    fields = list(config.iterfind(".//FormulaField")) if config is not None else []
    if not fields:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    # Alteryx evaluates formula fields top to bottom and a later field can
    # reference an earlier one, so each gets its own CTE layer.
    ctes = []
    current = src
    for index, ff in enumerate(fields, start=1):
        target = ff.get("field", f"NewField{index}")
        result = ctx.translator.translate(ff.get("expression", ""))
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{target}: {warning}")
        name = cte_name(tool) if index == len(fields) else f"{cte_name(tool)}_s{index}"

        body, new_schema = _add_or_overwrite_column(ctx, current, target, result.sql)
        if new_schema is None:
            ctx.flag(tool, "review",
                f"'{target}' is emitted as 'SELECT *, ... AS {target}'. Field types aren't "
                f"tracked, so if {target} already exists upstream (a Formula overwriting an "
                "existing field, a common Alteryx pattern), this produces a duplicate column "
                "and the SQL will fail to run. Add an explicit EXCLUDE or column list once the "
                "upstream schema is confirmed.")
        else:
            ctx.known_schema[name] = new_schema
        ctes.append((name, body))
        current = name
    return ctes
```

**XML config shape:** `<FormulaFields><FormulaField field="NewCol" expression="[A] + [B]"/>...</FormulaFields>`.

```python
def emit_multi_row_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) \
        or "MultiRowResult"

    partition_fields = [_quote_alias(f.get("field", "")) for f in config.iterfind("GroupByFields/Field") if f.get("field")]
    partition_by = ", ".join(partition_fields) or None

    expression = _text(config, "Expression")
    result = ctx.translator.translate(expression, multi_row={"partition_by": partition_by, "order_by": None})
    for warning in result.warnings:
        ctx.flag(tool, "review", f"{target}: {warning}")

    other_rows = _text(config, "OtherRows", "Empty")
    if other_rows.lower() != "empty":
        ctx.flag(tool, "review",
            f"'{target}': OtherRows is set to '{other_rows}', not the default 'Empty'. "
            "LAG/LEAD's NULL-when-missing default doesn't reproduce this; add a third "
            "argument to LAG/LEAD with the intended fill value.")
    name = cte_name(tool)
    body, new_schema = _add_or_overwrite_column(ctx, src, target, result.sql)
    if new_schema is not None:
        ctx.known_schema[name] = new_schema
    elif is_update:
        ctx.flag(tool, "review",
            f"'{target}' overwrites an existing field via 'SELECT *, ... AS {target}'; "
            "this produces a duplicate column and the SQL will fail to run. Add an "
            "explicit EXCLUDE or column list once the upstream schema is confirmed.")
    return [(name, body)]
```

**XML config shape:** `<UpdateField value="False"/><CreateField_Name>RunningTotal</CreateField_Name><Expression>[Row-1:RunningTotal] + [Amount]</Expression><GroupByFields><Field field="CustomerID"/></GroupByFields><OtherRows>Empty</OtherRows>`.
The formula language's `[Row-1:Field]`/`[Row+2:Field]` syntax only resolves
to `LAG`/`LEAD` when this specific emitter passes `multi_row=` to
`translate()` — every other emitter leaves it as a flagged TODO, since only
MultiRowFormula operates in a row-relative context.

```python
def emit_multi_field_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    fields: list[str] = []
    has_wildcard = False
    for f in config.iterfind("Fields/Field"):
        name = f.get("name", "")
        selected = (f.get("selected", "True") or "True").lower() == "true"
        if not selected:
            continue
        if name.startswith("*Unknown"):
            has_wildcard = True
            continue
        if name:
            fields.append(name)

    if has_wildcard:
        ctx.flag(tool, "review",
            "MultiFieldFormula includes *Unknown dynamic fields; SQL cannot express "
            "'everything else', so only the explicitly listed fields were translated.")

    expression_raw = _text(config, "Expression")
    if not fields or not expression_raw:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    copy_output = _attr_flag(config, "CopyOutput")
    addon = _text(config, "NewFieldAddOn")
    addon_is_prefix = _text(config, "NewFieldAddOnPos", "Suffix").lower() == "prefix"

    ctes = []
    current = src
    for index, field_name in enumerate(fields, start=1):
        # Alteryx substitutes these two placeholders per field before
        # evaluating; doing the same substitution on the RAW expression text
        # (before translate()) lets the normal [Field]/"literal" pipeline
        # handle everything else correctly, same as a plain Formula field.
        field_expr = (
            expression_raw.replace("[_CurrentField_]", f"[{field_name}]")
            .replace("[_CurrentFieldName_]", f'"{field_name}"')
        )
        result = ctx.translator.translate(field_expr)
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{field_name}: {warning}")

        if copy_output:
            target = f"{addon}{field_name}" if addon_is_prefix else f"{field_name}{addon}"
        else:
            target = field_name
        name = cte_name(tool) if index == len(fields) else f"{cte_name(tool)}_s{index}"
        body, new_schema = _add_or_overwrite_column(ctx, current, target, result.sql)
        if new_schema is not None:
            ctx.known_schema[name] = new_schema
        elif not copy_output:
            ctx.flag(tool, "review",
                f"'{target}' overwrites an existing field via 'SELECT *, ... AS {target}'; "
                "this produces a duplicate column and the SQL will fail to run. Add an "
                "explicit EXCLUDE or column list once the upstream schema is confirmed.")
        ctes.append((name, body))
        current = name
    return ctes
```

**XML config shape:** `<Fields><Field name="Jan" selected="True"/>...<Field name="*Unknown" selected="True"/></Fields><CopyOutput value="False"/><NewFieldAddOn>_pct</NewFieldAddOn><NewFieldAddOnPos>Suffix</NewFieldAddOnPos><Expression>[_CurrentField_] / 100</Expression>`.
`[_CurrentField_]` and `[_CurrentFieldName_]` (as a string literal) are the
two special placeholders substituted per-field before translation.

```python
def emit_generate_rows(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) \
        or "GeneratedValue"
    quoted_target = _quote_alias(target)

    # Expression_Cond/Expression_Loop reference the loop variable as a BARE
    # word matching the target field's own name (unlike every other field
    # reference, which uses [Brackets]). Wrapping it in brackets first routes
    # it through the same field-quoting logic as everything else.
    bare_target_re = re.compile(r"\b" + re.escape(target) + r"\b")
    cond_expr = bare_target_re.sub(f"[{target}]", _text(config, "Expression_Cond"))
    loop_expr = bare_target_re.sub(f"[{target}]", _text(config, "Expression_Loop"))
    init_expr = _text(config, "Expression_Init")

    init_result = ctx.translator.translate(init_expr)
    cond_result = ctx.translator.translate(cond_expr)
    loop_result = ctx.translator.translate(loop_expr)
    for label, result in (("init", init_result), ("condition", cond_result), ("loop", loop_result)):
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{target} ({label} expression): {warning}")

    ctx.needs_recursive_with = True
    ctx.flag(tool, "review",
        f"'{target}' is emitted as a recursive CTE (Generate Rows -> a SQL WHILE loop). "
        "Most engines cap recursion depth (Snowflake defaults to 100 levels) — raise it "
        "if a source row needs to generate more rows than that.")

    name = cte_name(tool)
    if ctx.translator.dialect == "snowflake":
        recursive_select = (
            f"SELECT {name}.* EXCLUDE ({quoted_target}), ({loop_result.sql}) AS {quoted_target}\n"
            f"            FROM {name}"
        )
    else:
        if ctx.translator.dialect == "oracle":
            ctx.flag(tool, "review",
                f"'{target}': Oracle has no SELECT * EXCLUDE; the recursive step keeps "
                "the prior iteration's column alongside the newly computed one, a "
                "duplicate column that will fail to run. Add an explicit column list "
                "once the upstream schema is confirmed.")
        recursive_select = f"SELECT {name}.*, ({loop_result.sql}) AS {quoted_target}\n            FROM {name}"

    body = (
        f"    SELECT * FROM (\n"
        f"        SELECT {src}.*, ({init_result.sql}) AS {quoted_target}\n"
        f"        FROM {src}\n"
        f"    ) _init\n"
        f"    WHERE ({cond_result.sql})\n"
        f"    UNION ALL\n"
        f"    SELECT * FROM (\n"
        f"        {recursive_select}\n"
        f"    ) _next\n"
        f"    WHERE ({cond_result.sql})"
    )
    return [(name, body)]
```

**XML config shape:** `<UpdateField value="False"/><CreateField_Name>Counter</CreateField_Name><Expression_Init>1</Expression_Init><Expression_Cond>Counter &lt; 10</Expression_Cond><Expression_Loop>Counter + 1</Expression_Loop>`.
This is a `WITH RECURSIVE` CTE — one Generate Rows anywhere in the workflow
flips the *entire* `WITH` clause to `WITH RECURSIVE` (RECURSIVE applies to
the whole clause, not per-CTE), tracked via `ctx.needs_recursive_with`. This
was verified end-to-end by actually executing the generated SQL in DuckDB.

### 6.4 Join — the Right_ prefix collision behavior

```python
def emit_join(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    left = upstream.get("Left")
    right = upstream.get("Right")
    if not left or not right:
        ctx.flag(tool, "blocker", "Join is missing a Left or Right input.")
        return [(cte_name(tool, "Join"), f"    SELECT * FROM {left or right or 'MISSING_INPUT'}")]

    config = tool.config
    left_fields: list[str] = []
    right_fields: list[str] = []
    for info in (config.iterfind("JoinInfo") if config is not None else []):
        target = left_fields if info.get("connection") == "Left" else right_fields
        target.extend(f.get("field", "") for f in info.iterfind("Field"))

    if not left_fields or not right_fields:
        ctx.flag(tool, "blocker",
            "Join has no key fields on one or both sides (join by record position?). "
            "Emitted as a cross-join placeholder — write the join condition by hand.")
        join_body = (
            f"    -- TODO: no join key fields found; replace with the real join condition\n"
            f"    SELECT l.*, r.*\n    FROM {left} l\n    CROSS JOIN {right} r"
        )
        return [(cte_name(tool, "Join"), join_body)]

    if len(left_fields) != len(right_fields):
        ctx.flag(tool, "review",
            f"Join has {len(left_fields)} left key field(s) but {len(right_fields)} right "
            "key field(s); only the first matching pairs are used in the ON clause below. "
            "Verify the join condition manually.")
    on_clause = " AND ".join(f"l.{_quote_alias(lf)} = r.{_quote_alias(rf)}" for lf, rf in zip(left_fields, right_fields))

    left_schema = ctx.schema_for(left)
    right_schema = ctx.schema_for(right)
    join_name = cte_name(tool, "Join")
    if left_schema is not None and right_schema is not None:
        # Both sides known: reproduce Alteryx's REAL behavior — a right-side
        # column whose name collides with a left-side one gets a 'Right_'
        # prefix — instead of the 'l.*, r.*' guess that only flags the risk.
        left_set = set(left_schema)
        right_cols = []
        right_names = []
        for col in right_schema:
            if col in left_set:
                alias = f"Right_{col}"
                right_cols.append(f"r.{_quote_alias(col)} AS {_quote_alias(alias)}")
                right_names.append(alias)
            else:
                right_cols.append(f"r.{_quote_alias(col)}")
                right_names.append(col)
        select_list = ",\n        ".join([f"l.{_quote_alias(c)}" for c in left_schema] + right_cols)
        join_body = f"    SELECT\n        {select_list}\n    FROM {left} l\n    INNER JOIN {right} r\n        ON {on_clause}"
        ctx.known_schema[join_name] = left_schema + right_names
    else:
        ctx.flag(tool, "review",
            "Alteryx's J output renames duplicate right-side columns with a 'Right_' "
            "prefix. 'l.*, r.*' will collide on shared names — set an explicit "
            "column list before running (upstream schema wasn't known, so this "
            "couldn't be resolved automatically).")
        join_body = f"    SELECT l.*, r.*\n    FROM {left} l\n    INNER JOIN {right} r\n        ON {on_clause}"

    left_body = (
        f"    SELECT l.*\n    FROM {left} l\n    LEFT JOIN {right} r\n        ON {on_clause}\n"
        f"    WHERE r.{_quote_alias(right_fields[0])} IS NULL"
    )
    right_body = (
        f"    SELECT r.*\n    FROM {right} r\n    LEFT JOIN {left} l\n        ON {on_clause}\n"
        f"    WHERE l.{_quote_alias(left_fields[0])} IS NULL"
    )
    left_anchor_name = cte_name(tool, "Left")
    right_anchor_name = cte_name(tool, "Right")
    if left_schema is not None:
        ctx.known_schema[left_anchor_name] = left_schema
    if right_schema is not None:
        ctx.known_schema[right_anchor_name] = right_schema
    return [
        (join_name, join_body),
        (left_anchor_name, left_body),
        (right_anchor_name, right_body),
    ]
```

**XML config shape:** `<JoinInfo connection="Left"><Field field="ID"/></JoinInfo><JoinInfo connection="Right"><Field field="ID"/></JoinInfo>`.
Three output anchors: **`Left`** (unmatched left rows, an anti-join),
**`Join`** (the inner join), **`Right`** (unmatched right rows). The
`Right_` collision-prefix behavior is real, documented Alteryx behavior —
not guessed — and only reproducible when both sides' schemas are known
(otherwise falls back to `l.*, r.*` with a flagged collision risk).

### 6.5 Summarize / Sort / Unique / Append Fields

```python
def emit_summarize(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    group_by: list[str] = []
    aggregates: list[str] = []
    output_names: list[str] = []

    for sf in (config.iterfind(".//SummarizeField") if config is not None else []):
        field_name = sf.get("field", "")
        qfield = _quote_alias(field_name)
        action = (sf.get("action", "") or "").lower()
        alias = sf.get("rename") or f"{action}_{field_name}"
        output_names.append(alias if action != "groupby" or alias != field_name else field_name)
        if action == "groupby":
            group_by.append(qfield if alias == field_name else f"{qfield} AS {_quote_alias(alias)}")
            continue
        template = AGG_MAP.get(action)
        if template is None:
            ctx.flag(tool, "review", f"Unmapped aggregate '{action}' on {field_name}.")
            aggregates.append(f"/* TODO {action} */ NULL AS {_quote_alias(alias)}")
            continue
        if action in ("first", "last"):
            ctx.flag(tool, "review",
                f"'{action}' on {field_name} depends on row order; MIN/MAX substituted. "
                "Use FIRST_VALUE with an explicit ORDER BY if order matters.")
        if action == "concat" and ctx.translator.dialect == "oracle":
            # Oracle's LISTAGG requires WITHIN GROUP (ORDER BY ...); Snowflake's
            # doesn't. Order isn't tracked here, so a stable, arbitrary
            # ORDER BY is picked and flagged for review.
            ctx.flag(tool, "review",
                f"Oracle LISTAGG on {field_name} needs an explicit WITHIN GROUP ORDER BY; "
                f"'{field_name}' was used as a stable placeholder. Confirm the intended order.")
            aggregates.append(f"LISTAGG({qfield}, ', ') WITHIN GROUP (ORDER BY {qfield}) AS {_quote_alias(alias)}")
            continue
        aggregates.append(f"{template.format(field=qfield)} AS {_quote_alias(alias)}")

    select_list = group_by + aggregates
    if not select_list:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    body = "    SELECT\n        " + ",\n        ".join(select_list) + f"\n    FROM {src}"
    if group_by:
        keys = ", ".join(g.split(" AS ")[0] for g in group_by)
        body += f"\n    GROUP BY {keys}"
    name = cte_name(tool)
    ctx.known_schema[name] = output_names  # Summarize always fully determines its own schema
    return [(name, body)]


def emit_sort(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    name = cte_name(tool)
    parts = []
    for f in (config.iterfind(".//SortInfo/Field") if config is not None else []):
        direction = "DESC" if (f.get("order", "") or "").lower().startswith("desc") else "ASC"
        parts.append(f"{_quote_alias(f.get('field', ''))} {direction}")
    if not parts:
        _propagate_schema(ctx, src, name)
        return [(name, f"    SELECT * FROM {src}")]
    ctx.flag(tool, "info",
        "Sort order is not guaranteed to survive downstream CTEs. Keep the "
        "ORDER BY on the final SELECT instead if it matters.")
    _propagate_schema(ctx, src, name)
    return [(name, f"    SELECT * FROM {src}\n    ORDER BY {', '.join(parts)}")]


def emit_unique(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    keys = [_quote_alias(f.get("field", "")) for f in (config.iterfind(".//Field") if config is not None else [])]
    if not keys:
        return [(cte_name(tool, "Unique"), f"    SELECT DISTINCT * FROM {src}")]
    partition = ", ".join(keys)
    ctx.flag(tool, "review", "Unique picks the first row by input order; ROW_NUMBER needs a deterministic ORDER BY.")
    numbered = f"    SELECT *, ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY 1) AS _rn\n    FROM {src}"
    helper = f"{cte_name(tool)}_ranked"
    schema = ctx.schema_for(src)
    unique_name = cte_name(tool, "Unique")
    duplicate_name = cte_name(tool, "Duplicate")
    if schema is not None:
        # Known schema: explicit column list drops the _rn helper on ANY
        # dialect — no EXCLUDE dependency needed.
        cols = ", ".join(_quote_alias(c) for c in schema)
        unique_select = f"    SELECT {cols} FROM {helper} WHERE _rn = 1"
        duplicate_select = f"    SELECT {cols} FROM {helper} WHERE _rn > 1"
        ctx.known_schema[unique_name] = schema
        ctx.known_schema[duplicate_name] = schema
    elif ctx.translator.dialect == "snowflake":
        unique_select = f"    SELECT * EXCLUDE (_rn) FROM {helper} WHERE _rn = 1"
        duplicate_select = f"    SELECT * EXCLUDE (_rn) FROM {helper} WHERE _rn > 1"
    else:
        # EXCLUDE is Snowflake/DuckDB-only. Without a known column list,
        # leave _rn in place rather than emit invalid SQL — flagged.
        ctx.flag(tool, "review",
            f"'{ctx.translator.dialect}' has no SELECT * EXCLUDE equivalent; the helper "
            "column '_rn' is left in the Unique/Duplicate output. Drop it with an "
            "explicit column list once the schema is known.")
        unique_select = f"    SELECT * FROM {helper} WHERE _rn = 1"
        duplicate_select = f"    SELECT * FROM {helper} WHERE _rn > 1"
    return [(helper, numbered), (unique_name, unique_select), (duplicate_name, duplicate_select)]


def emit_append_fields(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    # Anchors are literally "Targets" and "Source" in the XML (not "Target").
    target = upstream.get("Targets") or upstream.get("Target")
    source = upstream.get("Source")
    if not target or not source:
        ctx.flag(tool, "blocker", "Append Fields is missing a Target or Source input.")
        return [(cte_name(tool), f"    SELECT * FROM {target or source or 'MISSING_INPUT'}")]
    ctx.flag(tool, "review",
        "Append Fields is a full cross join (cartesian product) of Target x Source. "
        "'t.*, s.*' will collide on any shared column names — set an explicit column "
        "list before running.")
    body = f"    SELECT t.*, s.*\n    FROM {target} t\n    CROSS JOIN {source} s"
    return [(cte_name(tool), body)]
```

**XML shapes:** Summarize:
`<SummarizeFields><SummarizeField field="Region" action="GroupBy" rename="Region"/><SummarizeField field="Amount" action="Sum" rename="Total"/>...</SummarizeFields>`
(13 aggregate actions map via `AGG_MAP` above). Sort:
`<SortInfo><Field field="Amount" order="Descending"/>...</SortInfo>`.
Unique: a flat list of `<Field field="..."/>` elements as the uniqueness
key; two output anchors, **`Unique`** and **`Duplicate`**. Append Fields:
inputs are two anchors literally named **`Targets`** and **`Source`** (not
"Target" — a naming trap in the XML itself).

### 6.6 Text To Columns / DateTime — verified against a real workflow

Both were built and verified against the **same real downloaded file**
(`challenge_2_atcodedog05_Solution.yxmd`), which happened to include its own
documented expected output — Field_1 = `"Mary had a little lamb whose
fleece was white as snow",123,'16-JUN-01'` split into `Poem` / `Poem_ID` /
`Poem_Read_Date` (parsed via `dd-Mon-yy` to `2001-06-16`). This let the
whole chain be checked against ground truth, not just eyeballed.

```python
def _sql_string_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _regex_char_class(chars: str) -> str:
    """Escape literal characters for safe use inside a `[...]` regex
    character class. Alteryx's Delimiters field is a SET of individual
    delimiter characters — any one of them splits, not the literal
    multi-character string — matching strtok()/STRTOK semantics, NOT a
    literal-substring split."""
    return re.sub(r"([\\\]^-])", r"\\\1", chars)


def emit_text_to_columns(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Verified against a real downloaded workflow's 'Split to Columns'
    config. 'Split to Rows' mode has a different, unverified XML shape and
    is flagged rather than guessed."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    name = cte_name(tool)
    if config is None:
        return [(name, f"    SELECT * FROM {src}")]

    field = _text(config, "Field")
    root_name = _text(config, "RootName") or "Col"
    delims = _attr(config, "Delimeters") or ","  # sic — Alteryx's own tag spelling
    num_fields_raw = _attr(config, "NumFields")
    num_fields = int(num_fields_raw) if num_fields_raw.isdigit() else 0
    error_handling = _text(config, "ErrorHandling", "Last")

    if not field or num_fields < 1:
        ctx.flag(tool, "blocker",
            "Text To Columns has no Field/NumFields configured, or is in 'Split to Rows' "
            "mode (only 'Split to Columns' mode is translated here). Passed the row "
            "through unchanged.")
        return [(name, f"    SELECT * FROM {src}")]

    if error_handling.lower() != "last":
        ctx.flag(tool, "review",
            f"Text To Columns' ErrorHandling is '{error_handling}', not the verified "
            "'Last' case -- the last column is emitted as a plain token extraction "
            "rather than a 'rest of the string' remainder. Verify this matches intent.")

    if ctx.schema_for(src) is None:
        ctx.flag(tool, "review",
            f"'{root_name}1'..'{root_name}{num_fields}' are emitted as 'SELECT *, ...'. "
            "Upstream schema isn't known, so if any of those names already exist, this "
            "produces a duplicate column and the SQL will fail to run.")

    dialect = ctx.translator.dialect
    field_ref = _quote_alias(field)
    class_literal = _sql_string_literal(_regex_char_class(delims))
    delim_literal = _sql_string_literal(delims)

    def token_expr(i: int) -> str:
        if dialect == "snowflake":
            return f"STRTOK({field_ref}, {delim_literal}, {i})"
        return f"REGEXP_SUBSTR({field_ref}, '[^' || {class_literal} || ']+', 1, {i})"

    def remainder_expr(skip: int) -> str:
        # Position right after the `skip`-th delimiter match; NULL (not the
        # whole string) when there aren't that many delimiters. REGEXP_INSTR's
        # option=1 (position-after-match) is shared syntax on BOTH dialects.
        pos = f"REGEXP_INSTR({field_ref}, '[' || {class_literal} || ']', 1, {skip}, 1)"
        return f"CASE WHEN {pos} = 0 THEN NULL ELSE SUBSTR({field_ref}, {pos}) END"

    ctes = []
    current = src
    for i in range(1, num_fields + 1):
        target = f"{root_name}{i}"
        if i == num_fields and num_fields > 1 and error_handling.lower() == "last":
            expr = remainder_expr(num_fields - 1)
        else:
            expr = token_expr(i)
        step_name = name if i == num_fields else f"{name}_s{i}"
        body, new_schema = _add_or_overwrite_column(ctx, current, target, expr)
        if new_schema is not None:
            ctx.known_schema[step_name] = new_schema
        ctes.append((step_name, body))
        current = step_name
    return ctes
```

**XML config shape (verified):**
```xml
<Field>Field_1</Field>
<ErrorHandling>Last</ErrorHandling>
<RootName>Col</RootName>
<Delimeters value=","/>
<NumFields value="3"/>
```
Snowflake has a native `STRTOK(string, delim_set, part_number)` function
that natively matches Alteryx's "any character in this set is a delimiter"
semantics. Oracle has no `STRTOK`, so it uses `REGEXP_SUBSTR` with a negated
character class instead. Both dialects share `REGEXP_INSTR(..., option=1)`
for the remainder-after-Nth-delimiter calculation the "Last" error-handling
mode needs.

```python
# Alteryx's DateTime TOOL format tokens (dd, Mon, yy, ...) — a DIFFERENT,
# letter-based vocabulary from the formula language's %-style
# DateTimeFormat/DateTimeParse function tokens above. Case is load-bearing,
# not decorative: lowercase 'mm' is minutes, uppercase 'MM' is month —
# mapped explicitly, longest token first so 'MM' isn't matched inside
# 'Month'/'Mon' and a lone 'm' doesn't misfire inside 'mm'.
_DATETIME_TOOL_FORMAT_TOKENS = {
    "yyyy": "YYYY", "Month": "MONTH", "Mon": "MON",
    "HH": "HH24", "hh": "HH12", "dd": "DD", "MM": "MM", "mm": "MI", "ss": "SS", "tt": "AM",
    "yy": "YY", "H": "HH24", "h": "HH12", "d": "DD", "M": "MM", "m": "MI", "s": "SS",
}
_DATETIME_TOOL_FORMAT_RE = re.compile(
    "|".join(re.escape(tok) for tok in sorted(_DATETIME_TOOL_FORMAT_TOKENS, key=len, reverse=True))
)
_DATETIME_TIME_SQL_TOKENS = {"HH24", "HH12", "MI", "SS", "AM"}


def _translate_datetime_tool_format(alteryx_format: str) -> tuple[str, bool]:
    has_time = False
    def repl(match: re.Match) -> str:
        nonlocal has_time
        sql_token = _DATETIME_TOOL_FORMAT_TOKENS[match.group(0)]
        if sql_token in _DATETIME_TIME_SQL_TOKENS:
            has_time = True
        return sql_token
    return _DATETIME_TOOL_FORMAT_RE.sub(repl, alteryx_format), has_time


def emit_datetime(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """IsFrom=False -> String to Date/Time (TO_DATE/TO_TIMESTAMP, chosen by
    whether the format has a time component); IsFrom=True -> Date/Time to
    String (TO_CHAR)."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    name = cte_name(tool)
    if config is None:
        return [(name, f"    SELECT * FROM {src}")]

    is_from = _attr_flag(config, "IsFrom")
    input_field = _text(config, "InputFieldName")
    output_field = _text(config, "OutputFieldName") or input_field
    alteryx_format = _text(config, "Format")

    if not input_field or not alteryx_format:
        return [(name, f"    SELECT * FROM {src}")]

    sql_format, has_time = _translate_datetime_tool_format(alteryx_format)
    format_literal = _sql_string_literal(sql_format)
    field_ref = _quote_alias(input_field)

    if is_from:
        expr = f"TO_CHAR({field_ref}, {format_literal})"
    else:
        fn = "TO_TIMESTAMP" if has_time else "TO_DATE"
        expr = f"{fn}({field_ref}, {format_literal})"

    body, new_schema = _add_or_overwrite_column(ctx, src, output_field, expr)
    if new_schema is not None:
        ctx.known_schema[name] = new_schema
    return [(name, body)]
```

**XML config shape (verified):**
```xml
<IsFrom value="False"/>
<InputFieldName>Col3</InputFieldName>
<Format>dd-Mon-yy</Format>
<OutputFieldName>Poem_Read_Date</OutputFieldName>
```

### 6.7 RegEx — 4 modes

```python
def _regex_literal(text: str, dialect: str) -> str:
    # Snowflake single-quoted literals process C-style backslash escapes by
    # default, so a literal backslash (ubiquitous in regex, e.g. \d, \1
    # backreferences) must be doubled to survive. Oracle's literals do NOT
    # interpret backslash at all — doubling there would insert two literal
    # backslashes and silently break the pattern.
    escaped = text.replace("\\", "\\\\") if dialect == "snowflake" else text
    return "'" + escaped.replace("'", "''") + "'"


def emit_regex(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    field = _text(config, "Field")
    pattern = _attr(config, "RegExExpression")
    dialect = ctx.translator.dialect
    pattern_literal = _regex_literal(pattern, dialect)
    case_insensitive = _attr_flag(config, "CaseInsensitve")  # sic — Alteryx's own tag typo
    method = _text(config, "Method", "Match")

    if method == "Match":
        target = _text(config, "Match/Field") or f"{field}_Matched"
        if dialect == "oracle":
            flags = ", 'i'" if case_insensitive else ""
            expr = f"REGEXP_LIKE({_quote_alias(field)}, {pattern_literal}{flags})"
            ctx.flag(tool, "review",
                f"'{target}': Oracle REGEXP_LIKE is a boolean condition (pre-23c) — valid in "
                "WHERE/CASE WHEN but not as a plain SELECT column value. Verify the context.")
        else:
            flags = ", 'i'" if case_insensitive else ""
            expr = f"RLIKE({_quote_alias(field)}, {pattern_literal}{flags})"
        body = f"    SELECT\n        *,\n        {expr} AS {_quote_alias(target)}\n    FROM {src}"
        return [(cte_name(tool), body)]

    if method == "Replace":
        replacement = _regex_literal(_attr(config, "Replace", attr="expression"), dialect)
        expr = f"REGEXP_REPLACE({_quote_alias(field)}, {pattern_literal}, {replacement})"
        if case_insensitive:
            ctx.flag(tool, "review",
                f"RegEx Replace on '{field}' is case-insensitive in Alteryx; verify "
                "REGEXP_REPLACE's default case sensitivity and add a match-parameter "
                "argument if it doesn't already match.")
        name = cte_name(tool)
        schema = ctx.schema_for(src)
        if schema is not None:
            body, new_schema = _add_or_overwrite_column(ctx, src, field, expr)
            ctx.known_schema[name] = new_schema
        elif dialect == "snowflake":
            body = (
                f"    SELECT\n        * EXCLUDE ({_quote_alias(field)}),\n"
                f"        {expr} AS {_quote_alias(field)}\n    FROM {src}"
            )
        else:
            if dialect == "oracle":
                ctx.flag(tool, "review",
                    f"'{field}': Oracle has no SELECT * EXCLUDE; the replaced value collides "
                    "with the original column, a duplicate column that will fail to run. Add "
                    "an explicit column list once the upstream schema is confirmed.")
            body = f"    SELECT\n        *,\n        {expr} AS {_quote_alias(field)}\n    FROM {src}"
        return [(name, body)]

    # ParseComplex (user-named output fields) / ParseSimple (generic
    # RegExOut1..N) both extract capture groups the same way.
    if method == "ParseSimple" and _attr_flag(config, "ParseSimple/SplitToRows"):
        ctx.flag(tool, "blocker",
            "RegEx Parse with 'split to rows' needs a table-generating function (one row "
            "per match), structurally different from the other RegEx modes here — write "
            "by hand.")
        return [(cte_name(tool), f"    -- TODO: RegEx split-to-rows not translated\n    SELECT * FROM {src}")]

    if method == "ParseSimple":
        num_fields = int(_attr(config, "ParseSimple/NumFields", default="1") or "1")
        group_names = [f"RegExOut{i}" for i in range(1, num_fields + 1)]
    else:
        group_names = [f.get("field", f"RegExOut{i}") for i, f in enumerate(config.iterfind("ParseComplex/Field"), start=1)]

    if not group_names:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    ctx.flag(tool, "review",
        "RegEx group-extraction syntax (the 'e' extract flag / subexpr argument position) "
        "is version-sensitive on some engines — verify against your actual Snowflake/Oracle "
        "version.")
    projections = []
    for i, name in enumerate(group_names, start=1):
        if dialect == "oracle":
            flags = "'i'" if case_insensitive else "'c'"
            expr = f"REGEXP_SUBSTR({_quote_alias(field)}, {pattern_literal}, 1, 1, {flags}, {i})"
        else:
            flags = "e" + ("i" if case_insensitive else "")
            expr = f"REGEXP_SUBSTR({_quote_alias(field)}, {pattern_literal}, 1, 1, '{flags}', {i})"
        projections.append(f"{expr} AS {_quote_alias(name)}")
    cols = ",\n        ".join(projections)
    body = f"    SELECT\n        *,\n        {cols}\n    FROM {src}"
    return [(cte_name(tool), body)]
```

**XML shape:** `<Field>Col</Field><RegExExpression value="^\\d+$"/><CaseInsensitve value="False"/><Method>Match</Method>` (note the literal typo `CaseInsensitve` — that's Alteryx's own tag name, must be matched exactly). Match mode adds `<Match><Field>OutName</Field></Match>`; Replace adds `<Replace expression="..."/>`; ParseSimple/ParseComplex extract regex capture groups into new fields, with an optional `<SplitToRows value="True"/>` mode that isn't supported (needs a table-generating function, structurally different).

### 6.8 Transpose / CrossTab / DynamicRename / DynamicSelect

```python
def emit_transpose(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    key_fields = [f.get("field", "") for f in config.iterfind("KeyFields/Field") if f.get("field")]
    data_fields: list[str] = []
    has_wildcard = False
    for f in config.iterfind("DataFields/Field"):
        fname = f.get("field", "")
        selected = (f.get("selected", "True") or "True").lower() == "true"
        if not selected:
            continue
        if fname.startswith("*Unknown"):
            has_wildcard = True
            continue
        if fname:
            data_fields.append(fname)

    if has_wildcard:
        ctx.flag(tool, "review",
            "Transpose includes *Unknown dynamic fields; SQL cannot express 'everything "
            "else', so only the explicitly selected data fields were unpivoted.")

    name = cte_name(tool)
    if not data_fields:
        return [(name, f"    SELECT * FROM {src}")]

    key_cols = ", ".join(_quote_alias(k) for k in key_fields)
    prefix = f"{key_cols}, " if key_cols else ""
    branches = [
        f"    SELECT {prefix}{_sql_string_literal(f)} AS Name, {_quote_alias(f)} AS Value\n    FROM {src}"
        for f in data_fields
    ]
    ctx.known_schema[name] = key_fields + ["Name", "Value"]
    return [(name, "\n    UNION ALL\n".join(branches))]
```

**XML shape:** `<KeyFields><Field field="ID"/></KeyFields><DataFields><Field field="Jan" selected="True"/>...</DataFields>`. Output: one `Name`/`Value` pair-row per selected data field, `UNION ALL`'d together — fully self-contained from its own config, no cached-schema dependency.

```python
_CROSSTAB_HEADER_SOURCE_RE = re.compile(r"^CrossTab:Header:[^:]+:(.*):[^:]+:$")


def emit_cross_tab(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    name = cte_name(tool)
    if config is None:
        return [(name, f"    SELECT * FROM {src}")]

    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    header_field = _attr(config, "HeaderField", attr="field")
    data_field = _attr(config, "DataField", attr="field")
    method = (_attr(config, "Methods/Method", attr="method") or "Sum").lower()
    agg_template = AGG_MAP.get(method, "SUM({field})")

    # CrossTab pivots on the DISTINCT VALUES of header_field — data, not
    # structure, and unknowable from the XML alone UNLESS Alteryx cached the
    # already-resolved header values (source attribute on each cached Field).
    if tool.cached_output_source:
        group_cols = [_quote_alias(g) for g in group_fields]
        projections = list(group_cols)
        resolved_names = []
        for col_name, source in tool.cached_output_source.items():
            match = _CROSSTAB_HEADER_SOURCE_RE.match(source or "")
            if not match:
                continue
            header_value = _sql_string_literal(match.group(1))
            case_expr = f"CASE WHEN {_quote_alias(header_field)} = {header_value} THEN {_quote_alias(data_field)} ELSE NULL END"
            projections.append(f"{agg_template.format(field=case_expr)} AS {_quote_alias(col_name)}")
            resolved_names.append(col_name)
        if resolved_names:
            ctx.flag(tool, "info",
                "CrossTab pivot columns were resolved from Alteryx's cached output schema "
                "(the last-known distinct header values). Re-verify if the source data's "
                "distinct values may have changed since the workflow was last run.")
            body = "    SELECT\n        " + ",\n        ".join(projections) + f"\n    FROM {src}"
            if group_cols:
                body += f"\n    GROUP BY {', '.join(group_cols)}"
            ctx.known_schema[name] = group_fields + resolved_names
            return [(name, body)]

    ctx.flag(tool, "blocker",
        "CrossTab pivots on the distinct values of a data column, which can't be known "
        "from the workflow's structure alone, and no cached output schema was found in "
        "this file to resolve them from. Provide the pivot columns by hand, or re-run "
        "the workflow in Designer (with a live connection) and re-export so Alteryx "
        "caches the resolved column list.")
    return [(name, f"    -- TODO: CrossTab needs known pivot values (see report)\n    SELECT * FROM {src}")]
```

**XML shape:** `<GroupFields><Field field="Name"/></GroupFields><HeaderField field="Category"/><DataField field="Value"/><Methods><Method method="Sum"/></Methods>`. The pivot column *values* only exist in `Properties/MetaInfo/RecordInfo/Field/@source`, formatted like `CrossTab:Header:Name:two or more races:Sum:` — `two or more races` is the actual resolved header value, extracted via `_CROSSTAB_HEADER_SOURCE_RE`. This is treated as **conditional aggregation** (`SUM(CASE WHEN header = 'value' THEN data END)`), one CASE per resolved distinct value.

```python
def emit_dynamic_rename(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    name = cte_name(tool)
    old_schema = ctx.schema_for(src)
    new_schema = tool.cached_output_schema
    # Dynamic Rename's actual old->new mapping comes from a second input
    # stream of data (or a formula) at runtime — not resolvable from config.
    if old_schema is not None and new_schema is not None and len(old_schema) == len(new_schema):
        projections = [
            _quote_alias(old) if old == new else f"{_quote_alias(old)} AS {_quote_alias(new)}"
            for old, new in zip(old_schema, new_schema)
        ]
        ctx.flag(tool, "info",
            "Dynamic Rename's column mapping was resolved from Alteryx's cached output "
            "schema (the last-known name mapping), paired positionally with the upstream "
            "schema. Re-verify if the mapping source data has changed since.")
        ctx.known_schema[name] = new_schema
        return [(name, "    SELECT\n        " + ",\n        ".join(projections) + f"\n    FROM {src}")]

    ctx.flag(tool, "blocker",
        "Dynamic Rename resolves its old->new column mapping from data at runtime (a "
        "second input stream or a formula), which can't be known from the workflow's "
        "structure alone. No cached output schema (or no known upstream schema) was "
        "available to resolve it from — provide the rename mapping by hand.")
    return [(name, f"    -- TODO: Dynamic Rename mapping not resolved\n    SELECT * FROM {src}")]


def emit_dynamic_select(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """NOT converted — registered so the report says exactly why instead of
    a generic 'unsupported tool' message."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "Formula") if config is not None else "Formula"
    ctx.flag(tool, "blocker",
        f"Dynamic Select mode '{mode}' isn't translated — 'FieldTypes' mode needs "
        "field-type tracking (not implemented) and 'Formula' mode evaluates a "
        "per-field-name predicate that would need a small expression evaluator (not "
        "implemented). Write the equivalent explicit column list by hand.")
    return [(cte_name(tool), f"    -- TODO: Dynamic Select ({mode}) not translated\n    SELECT * FROM {src}")]
```

**DynamicRename** has no discovered field-level XML for the mapping itself
— the mapping is genuinely runtime data (Alteryx's own cached output schema
is the *only* source). **DynamicSelect** is intentionally a stub emitter:
still registered (so it produces a specific, actionable diagnostic instead
of falling through to the generic "no emitter" blocker), but performs no
real translation — see §9 for what a real implementation would need.

### 6.9 Union / Running Total / Rank / Tile / Sample / Output / pass-through

```python
def emit_union(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    sources = [s for s in upstream.values() if s]
    if not sources:
        return [(cte_name(tool), "    SELECT NULL AS placeholder WHERE FALSE")]
    ctx.flag(tool, "review", "Union assumes matching column names/order across inputs.")
    body = "\n    UNION ALL\n".join(f"    SELECT * FROM {s}" for s in sources)
    return [(cte_name(tool), body)]


def emit_running_total(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    group_fields = [f.get("field", "") for f in config.iterfind("GroupByFields/Field") if f.get("field")]
    rt_fields = [f.get("field", "") for f in config.iterfind("RunningTotalFields/Field") if f.get("field")]
    if not rt_fields:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    ctx.flag(tool, "review",
        "Running Total is emitted as SUM() OVER(...) with a placeholder ORDER BY 1; "
        "Alteryx used physical stream order (usually the upstream Sort) — replace with "
        "the real ordering column(s).")
    partition_clause = f"PARTITION BY {', '.join(_quote_alias(g) for g in group_fields)} " if group_fields else ""
    rt_set = set(rt_fields)
    projections = [f"SUM({_quote_alias(f)}) OVER ({partition_clause}ORDER BY 1) AS {_quote_alias(f)}" for f in rt_fields]
    name = cte_name(tool)
    schema = ctx.schema_for(src)
    if schema is not None:
        # Known schema: each running-total field replaces its source column
        # in place (explicit list), instead of colliding with SELECT *.
        other_cols = [c for c in schema if c not in rt_set]
        prefix = ",\n        ".join(_quote_alias(c) for c in other_cols)
        prefix = f"{prefix},\n        " if other_cols else ""
        body = f"    SELECT\n        {prefix}" + ",\n        ".join(projections) + f"\n    FROM {src}"
        ctx.known_schema[name] = list(schema)  # overwrites in place, so schema is unchanged
    else:
        ctx.flag(tool, "review",
            "Each running-total field is also overwritten in place via 'SELECT *, ... "
            "AS same-name', a duplicate-column risk once the schema is known.")
        body = "    SELECT\n        *,\n        " + ",\n        ".join(projections) + f"\n    FROM {src}"
    return [(name, body)]


_RANK_MODE_MAP = {"ordinal": "ROW_NUMBER", "competition": "RANK", "dense": "DENSE_RANK"}


def emit_rank(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    mode = _attr(config, "RankingModes/Mode", default="Ordinal").lower()
    sort_fields = [
        (f.get("field", ""), f.get("order", "Ascending") or "Ascending")
        for f in config.iterfind("SortInfo/Field") if f.get("field")
    ]
    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    if not sort_fields:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    fn = _RANK_MODE_MAP.get(mode)
    if fn is None:
        ctx.flag(tool, "review", f"Rank mode '{mode}' has no direct SQL window-function mapping; ROW_NUMBER used as a fallback — verify tie-handling matches.")
        fn = "ROW_NUMBER"
    order_terms = ", ".join(f"{_quote_alias(f)} {'DESC' if o.lower().startswith('desc') else 'ASC'}" for f, o in sort_fields)
    partition_clause = f"PARTITION BY {', '.join(_quote_alias(g) for g in group_fields)} " if group_fields else ""
    target = "Rank"
    ctx.flag(tool, "info", f"Rank output field assumed to be named '{target}'; verify against the source tool if this doesn't match.")
    body = f"    SELECT\n        *,\n        {fn}() OVER ({partition_clause}ORDER BY {order_terms}) AS {target}\n    FROM {src}"
    return [(cte_name(tool), body)]


def emit_tile(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    method = _text(config, "Method", "EqualRecords")
    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    partition_clause = f"PARTITION BY {', '.join(_quote_alias(g) for g in group_fields)} " if group_fields else ""
    target = "Tile"

    if method != "EqualRecords":
        # EqualSum, SmartTile, ManualCutPoints, Unique: no confirmed schema
        # and no clean single-window-function equivalent.
        ctx.flag(tool, "blocker",
            f"Tile method '{method}' isn't translated (only EqualRecords -> NTILE is "
            "mapped here); write by hand.")
        return [(cte_name(tool), f"    -- TODO: Tile method '{method}' not translated\n    SELECT * FROM {src}")]

    num_tiles = _attr(config, "EqualRecords/NumTiles", default="1")
    sort_field = _text(config, "EqualRecords/EqualRecordsSortField")
    if not sort_field:
        ctx.flag(tool, "blocker", "Tile (EqualRecords) has no sort field configured; cannot determine tile order.")
        return [(cte_name(tool), f"    SELECT * FROM {src}")]
    ctx.flag(tool, "info", f"Tile output field assumed to be named '{target}'; verify against the source tool if this doesn't match.")
    body = f"    SELECT\n        *,\n        NTILE({num_tiles}) OVER ({partition_clause}ORDER BY {_quote_alias(sort_field)}) AS {target}\n    FROM {src}"
    return [(cte_name(tool), body)]


def emit_sample(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "First")
    n = _text(config, "N", "1")
    name = cte_name(tool)
    _propagate_schema(ctx, src, name)
    if mode.lower() not in ("first", ""):
        # Only "First N" maps to LIMIT. Last/Skip/1-of-every-N/percentage
        # sampling need different SQL that LIMIT alone can't reproduce.
        ctx.flag(tool, "review",
            f"Sample mode '{mode}' is not 'First N'; 'LIMIT {n}' does not reproduce "
            "Alteryx's Last/Skip/1-of-every-N/percentage sampling. Rewrite by hand.")
        return [(name, f"    -- TODO: Sample mode '{mode}' not translated (only "
                 f"'First N' is supported)\n    SELECT * FROM {src}\n    LIMIT {n}")]
    return [(name, f"    SELECT * FROM {src}\n    LIMIT {n}")]


def output_destination(tool: Tool) -> str:
    """Single source of truth for an Output tool's write target, so the
    report (ctx.targets) and the generated CREATE TABLE statement never
    disagree about where a workflow writes."""
    return _text(tool.config, "File") or tool.annotation or "TARGET_TABLE"


def emit_output(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    ctx.targets.append(output_destination(tool))
    return [(cte_name(tool), f"    SELECT * FROM {src}")]


def emit_passthrough(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Called for any tool.kind with no registered emitter. This is why the
    generated SQL ALWAYS runs end to end — every gap becomes a valid,
    flagged pass-through CTE instead of a hole in the output."""
    src = _only(upstream) or "MISSING_INPUT"
    detail = f" (macro: {tool.macro})" if tool.macro else ""
    ctx.flag(tool, "blocker",
        f"No emitter for '{tool.kind}'{detail}. Emitted as pass-through — logic here "
        "must be written by hand.")
    body = (
        f"    -- TODO: {tool.kind}{detail} not translated. Original plugin: {tool.plugin}\n"
        f"    SELECT * FROM {src}"
    )
    return [(cte_name(tool), body)]


def _only(upstream: dict[str, str]) -> str:
    for value in upstream.values():
        if value:
            return value
    return "MISSING_INPUT"


EMITTERS = {
    "Input": emit_input, "TextInput": emit_text_input, "Select": emit_select,
    "Filter": emit_filter, "Formula": emit_formula,
    "MultiRowFormula": emit_multi_row_formula, "MultiFieldFormula": emit_multi_field_formula,
    "GenerateRows": emit_generate_rows, "Join": emit_join, "AppendFields": emit_append_fields,
    "TextToColumns": emit_text_to_columns, "DateTime": emit_datetime, "RegEx": emit_regex,
    "RunningTotal": emit_running_total, "Transpose": emit_transpose, "CrossTab": emit_cross_tab,
    "DynamicRename": emit_dynamic_rename, "DynamicSelect": emit_dynamic_select,
    "Rank": emit_rank, "Tile": emit_tile, "Summarize": emit_summarize, "Sort": emit_sort,
    "Unique": emit_unique, "Union": emit_union, "Sample": emit_sample, "Output": emit_output,
}
SUPPORTED_KINDS = sorted(EMITTERS)
```

**XML shapes:** Running Total: `<GroupByFields><Field field="Region"/></GroupByFields><RunningTotalFields><Field field="Sales"/></RunningTotalFields>`. Rank: `<RankingModes><Mode value="Competition"/></RankingModes><SortInfo><Field field="Score" order="Descending"/></SortInfo><GroupFields>...</GroupFields>`. Tile: `<Method>EqualRecords</Method><EqualRecords><NumTiles value="4"/><EqualRecordsSortField>Score</EqualRecordsSortField></EqualRecords><GroupFields>...</GroupFields>`. Sample: `<Mode>First</Mode><N>10</N>`. Output: `<File>schema.table</File>`.

---

## 7. `alteryx_migrate/cli.py` — orchestration, full source

```python
"""Compile a parsed workflow into SQL, a lineage diagram, and a coverage report."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .emitters import (
    EMITTERS, SUPPORTED_KINDS, EmitContext, Issue, cte_name, emit_passthrough, output_destination,
)
from .expressions import ExpressionTranslator
from .parser import Workflow, parse_workflow

IMPLEMENTED_DIALECTS = {"snowflake", "oracle"}


@dataclass
class Compiled:
    workflow: Workflow
    sql: str
    lineage: str
    report: str
    issues: list[Issue] = field(default_factory=list)
    coverage: float = 0.0


def compile_workflow(workflow: Workflow, dialect: str = "snowflake",
                     quote_identifiers: bool = False) -> Compiled:
    translator = ExpressionTranslator(dialect=dialect, quote_identifiers=quote_identifiers)
    ctx = EmitContext(workflow=workflow, translator=translator)
    if dialect not in IMPLEMENTED_DIALECTS:
        ctx.issues.append(Issue(tool="(workflow)", severity="blocker", message=(
            f"--dialect {dialect} is not yet implemented (supported: "
            f"{', '.join(sorted(IMPLEMENTED_DIALECTS))}); every function and emitter "
            "below uses Snowflake syntax regardless of this flag. Review every "
            "expression by hand before running on this engine.")))

    outputs: dict[tuple[str, str], str] = {}
    ctes: list[tuple[str, str]] = []
    translated_tools = 0

    for tool_id in workflow.topological_order():
        tool = workflow.tools[tool_id]

        upstream: dict[str, str] = {}
        for anchor, edges in workflow.inputs_for(tool_id).items():
            for index, edge in enumerate(edges):
                key = anchor if index == 0 else f"{anchor}_{index + 1}"
                resolved = outputs.get((edge.origin_id, edge.origin_anchor))
                if resolved is None:
                    resolved = outputs.get((edge.origin_id, "Output"))
                if resolved:
                    upstream[key] = resolved

        emitter = EMITTERS.get(tool.kind)
        if emitter is None:
            emitted = emit_passthrough(tool, upstream, ctx)
        else:
            emitted = emitter(tool, upstream, ctx)
            translated_tools += 1

        ctes.extend(emitted)
        produced = {name for name, _ in emitted}
        for anchor in tool.output_anchors():
            candidate = cte_name(tool, anchor)
            outputs[(tool.tool_id, anchor)] = candidate if candidate in produced else emitted[-1][0]
        outputs.setdefault((tool.tool_id, "Output"), emitted[-1][0])

        # Alteryx's own cached schema (when present) is authoritative — it
        # overrides whatever an emitter may have tentatively inferred for
        # the same CTE, since it was resolved against real data/DB metadata.
        if tool.cached_output_schema is not None:
            ctx.known_schema[outputs[(tool.tool_id, "Output")]] = tool.cached_output_schema

    total = len(workflow.tools) or 1
    coverage = 100.0 * translated_tools / total

    sql = _render_sql(workflow, ctes, outputs, ctx)
    lineage = _render_lineage(workflow)
    report = _render_report(workflow, ctx, coverage, translated_tools)

    return Compiled(workflow=workflow, sql=sql, lineage=lineage, report=report,
                    issues=ctx.issues, coverage=coverage)


def _render_sql(workflow: Workflow, ctes, outputs, ctx: EmitContext) -> str:
    if not ctes:
        return "-- No tools found in workflow.\n"

    blocks = [f"{name} AS (\n{body}\n)" for name, body in ctes]
    with_keyword = "WITH RECURSIVE" if ctx.needs_recursive_with else "WITH"
    with_block = f"{with_keyword}\n" + ",\n".join(blocks)

    output_tools = [t for t in workflow.tools.values() if t.kind == "Output"]
    header = (
        f"-- Generated from: {workflow.path.name}\n"
        f"-- Workflow: {workflow.name}\n"
        f"-- Tools: {len(workflow.tools)}  |  Connections: {len(workflow.edges)}\n"
        "-- REVIEW BEFORE RUNNING. See the accompanying report for open items.\n\n"
    )

    if not output_tools:
        terminal = ctes[-1][0]
        return header + with_block + f"\nSELECT * FROM {terminal};\n"

    statements = []
    for tool in output_tools:
        target = outputs.get((tool.tool_id, "Output"), ctes[-1][0])
        destination = output_destination(tool)
        statements.append(
            f"CREATE OR REPLACE TABLE {destination} AS\n{with_block}\nSELECT * FROM {target};\n"
        )
    if len(statements) > 1:
        header += (
            "-- NOTE: this workflow has multiple outputs. Each statement below repeats\n"
            "-- the CTE block; consider materialising shared steps as views instead.\n\n"
        )
    return header + "\n".join(statements)


def _render_lineage(workflow: Workflow) -> str:
    lines = ["```mermaid", "flowchart LR"]
    for tool in workflow.tools.values():
        label = tool.kind if not tool.annotation else f"{tool.kind}<br/>{tool.annotation[:28]}"
        shape = "([{}])" if tool.kind in ("Input", "Output") else "[{}]"
        lines.append(f"    n{tool.tool_id}" + shape.format(f'"#{tool.tool_id} {label}"'))
    for edge in workflow.edges:
        anchor = "" if edge.origin_anchor in ("Output", "") else f"|{edge.origin_anchor}|"
        lines.append(f"    n{edge.origin_id} -->{anchor} n{edge.dest_id}")
    lines.append("```")
    return "\n".join(lines)


def _render_report(workflow: Workflow, ctx: EmitContext, coverage: float, translated: int,
                   emitters: dict = None) -> str:
    """`emitters` defaults to the SQL EMITTERS dict; the Snowpark target passes
    its own SNOWPARK_EMITTERS so "converted vs. needs hand-conversion" reflects
    that target's actual coverage, not SQL's."""
    if emitters is None:
        emitters = EMITTERS
    kinds = Counter(t.kind for t in workflow.tools.values())
    unsupported = {k: c for k, c in kinds.items() if k not in emitters}

    by_severity: dict[str, list[Issue]] = {"blocker": [], "review": [], "info": []}
    for issue in ctx.issues:
        by_severity.setdefault(issue.severity, []).append(issue)

    lines = [
        f"# Conversion report — {workflow.name}", "",
        f"**Source file:** `{workflow.path.name}`  ",
        f"**Tools:** {len(workflow.tools)}  |  **Connections:** {len(workflow.edges)}  ",
        f"**Automated coverage:** {coverage:.0f}% ({translated}/{len(workflow.tools)} tools)",
        "", "## Tool inventory", "", "| Tool | Count | Status |", "|---|---:|---|",
    ]
    for kind, count in kinds.most_common():
        status = "converted" if kind in emitters else "**manual**"
        lines.append(f"| {kind} | {count} | {status} |")

    if unsupported:
        lines += ["", "## Needs hand-conversion", ""]
        for kind, count in sorted(unsupported.items()):
            lines.append(f"- **{kind}** ×{count}")

    for severity, title in (("blocker", "Blockers"), ("review", "Review before running"), ("info", "Notes")):
        items = by_severity.get(severity) or []
        if not items:
            continue
        lines += ["", f"## {title}", ""]
        seen = set()
        for issue in items:
            key = (issue.tool, issue.message)
            if key in seen:
                continue
            seen.add(key)
            lines.append(f"- `{issue.tool}` — {issue.message}")

    if ctx.sources:
        lines += ["", "## Sources referenced", ""] + [f"- {s}" for s in dict.fromkeys(ctx.sources)]
    if ctx.targets:
        lines += ["", "## Write targets", ""] + [f"- {t}" for t in dict.fromkeys(ctx.targets)]

    orphans = workflow.containers_and_orphans()
    if orphans:
        lines += ["", "## Disconnected tools", "",
                  "These have no connections — usually disabled branches or leftovers.", ""]
        lines += [f"- #{o} ({workflow.tools[o].kind})" for o in orphans]

    lines += [
        "", "## Validation checklist", "",
        "Run these against the Alteryx output before signing off:", "",
        "1. Row count matches, per output.",
        "2. Column-level checksums on every numeric field (`SUM`, `SUM(ABS())`).",
        "3. Null counts per column.",
        "4. Distinct counts on all join keys, before and after each join.",
        "5. Spot-check 20 rows at the extremes (max, min, most recent).", "",
    ]
    return "\n".join(lines)


def convert_file(path: Path, out_dir: Path, dialect: str, quoted: bool, target: str = "sql"):
    workflow = parse_workflow(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = path.stem

    if target == "snowpark":
        from .snowpark import compile_workflow_snowpark  # deferred: not a core dependency
        compiled = compile_workflow_snowpark(workflow)
        (out_dir / f"{stem}.py").write_text(compiled.code)
        (out_dir / f"{stem}_report.md").write_text(compiled.report + "\n## Lineage\n\n" + compiled.lineage + "\n")
        return compiled

    compiled = compile_workflow(workflow, dialect=dialect, quote_identifiers=quoted)
    (out_dir / f"{stem}.sql").write_text(compiled.sql)
    (out_dir / f"{stem}_report.md").write_text(compiled.report + "\n## Lineage\n\n" + compiled.lineage + "\n")
    return compiled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="alteryx_migrate",
        description="Convert Alteryx .yxmd workflows into SQL, lineage, and a coverage report.",
    )
    parser.add_argument("inputs", nargs="*", help=".yxmd files or directories to convert")
    parser.add_argument("-o", "--out", default="out", help="output directory (default: out)")
    parser.add_argument("--dialect", default="snowflake", choices=["snowflake", "oracle", "generic"])
    parser.add_argument("--target", default="sql", choices=["sql", "snowpark"],
                        help="output format: SQL (default) or a Snowpark Python script")
    parser.add_argument("--quoted", action="store_true",
                        help='emit "QuotedIdentifiers" (case-sensitive) instead of bare names')
    parser.add_argument("--list-supported", action="store_true", help="print supported tools and exit")
    args = parser.parse_args(argv)

    if args.list_supported:
        print("Supported tools: " + ", ".join(SUPPORTED_KINDS))
        return 0
    if not args.inputs:
        parser.error("the following arguments are required: inputs")

    paths: list[Path] = []
    for raw in args.inputs:
        p = Path(raw)
        if p.is_dir():
            paths.extend(sorted(p.rglob("*.yxmd")) + sorted(p.rglob("*.yxmc")))
        else:
            paths.append(p)
    if not paths:
        print("No .yxmd files found.", file=sys.stderr)
        return 1

    out_dir = Path(args.out)
    total_cov = 0.0
    for path in paths:
        try:
            compiled = convert_file(path, out_dir, args.dialect, args.quoted, args.target)
        except Exception as exc:
            print(f"  FAILED  {path.name}: {exc}", file=sys.stderr)
            continue
        total_cov += compiled.coverage
        blockers = sum(1 for i in compiled.issues if i.severity == "blocker")
        print(f"  {path.name}: {compiled.coverage:.0f}% coverage, "
              f"{len(compiled.workflow.tools)} tools, {blockers} blocker(s)")

    print(f"\nWrote {len(paths)} workflow(s) to {out_dir}/ "
          f"— average coverage {total_cov / max(len(paths), 1):.0f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

**Key mechanics:**
- Every tool's resolved upstream is looked up by `(origin_tool_id,
  origin_anchor)` — falling back to `(origin_tool_id, "Output")` if the
  specific anchor wasn't produced (handles tools whose emitter names its CTE
  something other than the default). A second edge into the *same* anchor
  gets a suffixed key (`anchor_2`) so multi-input tools like Union or a
  multi-branch Append don't silently overwrite each other.
- `tool.cached_output_schema`, when present, **always overrides** whatever
  an emitter tentatively inferred — it's resolved against real data/DB
  metadata, strictly more trustworthy than static inference.
- `_render_report`'s `emitters` parameter is what lets `snowpark.py` reuse
  this exact function with its own `SNOWPARK_EMITTERS` dict, so "converted
  vs. needs hand-conversion" reflects whichever target actually ran —
  critical, since Snowpark's coverage isn't always identical to SQL's.

---

## 8. `alteryx_migrate/snowpark.py` — the Snowpark target

Snowpark isn't SQL with different syntax — it's a DataFrame API
(`.filter()`, `.with_column()`, `.join()`) with its own distinct
correctness traps, separate from (though overlapping with) the SQL traps in
§4:

1. **Python's `and`/`or`/`not` silently don't work** on Snowpark `Column`
   objects — they need `&`/`|`/`~`.
2. **`&`/`|` bind *tighter* than comparisons in Python** —
   `a > 1 | b > 2` parses as `a > (1 | b) > 2` without explicit parens. This
   is the single highest-value correctness feature in the whole translator.
3. Alteryx's bare `=` (equality, like SQL) must become Python `==` — get
   this wrong and it's either a `SyntaxError` (`col('x') ==` with nothing
   after) or, worse, an actual Python assignment.
4. `IF/THEN/ELSEIF/ELSE/ENDIF` (not just `IIF()`) needs real segment parsing
   — finding top-level `THEN`/`ELSEIF`/`ELSE`/`ENDIF` boundaries while
   tracking quote, paren, *and nested-IF* depth simultaneously.
5. `X IN (a, b, c)` needs real restructuring — `.isin(...)` is a method
   call on the value, not an operator the way SQL's bare `IN` already is.
6. Unlike raw SQL's `SELECT *, expr AS target`, Snowpark's
   `.with_column()` **replaces an existing column of the same name in
   place** — the "Formula overwrites a field" duplicate-column bug class
   from §5 structurally doesn't exist on this path.
7. For SQL functions with no confidently-known direct Python wrapper
   (`STRTOK`, `REGEXP_INSTR`), call `F.builtin("function_name")(...)`
   rather than guessing a wrapper's argument order/signature — `builtin()`
   invokes the identical underlying Snowflake SQL function the SQL target
   already uses, so behavior can't drift between targets.

### 8.1 `SnowparkExpressionTranslator` — full source

```python
"""Second output target: Snowpark Python instead of SQL."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from .emitters import (
    EmitContext, Issue, _attr, _attr_flag, _build_simple_filter_expression,
    _classify_source, _CROSSTAB_HEADER_SOURCE_RE, _propagate_schema, _quote_alias,
    _regex_char_class, _slug, _text, _translate_datetime_tool_format, output_destination,
)
from .cli import _render_lineage, _render_report
from .expressions import ExpressionTranslator
from .parser import Tool, Workflow

SUPPORTED_SNOWPARK_KINDS = (
    "Input", "TextInput", "Select", "Filter", "Formula", "MultiFieldFormula",
    "MultiRowFormula", "GenerateRows", "TextToColumns", "DateTime", "RegEx",
    "Join", "Summarize", "Sort", "Unique", "Union", "Sample", "AppendFields",
    "RunningTotal", "Rank", "Tile", "Transpose", "CrossTab", "DynamicRename",
    "Output",
)

IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _py_string_literal_end(text: str, start: int) -> int:
    """Python string rules (backslash-escape), NOT SQL's doubled-quote rule."""
    i = start + 1
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if text[i] == "'":
            return i + 1
        i += 1
    return n


@dataclass
class SnowparkResult:
    code: str
    warnings: list[str] = field(default_factory=list)


class SnowparkExpressionTranslator:
    def __init__(self):
        self.warnings: list[str] = []
        self.functions = self._build_function_map()
        self._multi_row: dict[str, str | None] | None = None
        self._multi_row_placeholders: dict[str, str] = {}

    def translate(self, expression: str, multi_row: dict[str, str | None] | None = None) -> SnowparkResult:
        self.warnings = []
        self._multi_row = multi_row
        self._multi_row_placeholders = {}
        if expression is None or not expression.strip():
            return SnowparkResult("F.lit(None)", ["Empty expression; emitted F.lit(None)."])
        code = self._translate_expr(expression).strip()
        for placeholder, resolved in self._multi_row_placeholders.items():
            code = code.replace(placeholder, resolved)
        return SnowparkResult(code, list(self.warnings))

    def _translate_expr(self, raw: str) -> str:
        """Entry point for both the top-level call and recursive re-entry
        (each IF/THEN/ELSEIF branch needs full re-translation from raw text)."""
        if_code = self._try_rewrite_if_expression(raw)
        if if_code is not None:
            return if_code
        # "X IN (a,b,c)" rewritten to a synthetic __ISIN__(value, ...) call
        # BEFORE literal/field normalisation, so the value still flows
        # through the normal passes once inside the synthetic call's parens.
        raw = self._IN_OPERATOR_RE.sub(lambda m: f"__ISIN__({m.group(1)}, ", raw)
        text = self._normalise_literals(raw)
        text = self._normalise_fields(text)
        text = self._normalise_keywords(text)
        # A user-added outer paren around a whole condition ("IF (A>1 && B>2)
        # THEN...") puts its && at paren-depth 1, invisible to
        # _wrap_boolean_ops's top-level scan — strip fully-redundant outer
        # parens first to expose it as top-level again.
        text = self._strip_redundant_outer_parens(text)
        text = self._wrap_boolean_ops(text)
        text = self._normalise_operators(text)
        text = self._rewrite_calls(text)
        return _collapse_whitespace(text)

    _IF_TOKEN_RE = re.compile(r"\b(IF|THEN|ELSEIF|ELSE|ENDIF)\b", re.I)
    _IN_OPERATOR_RE = re.compile(r'(\[[^\]]+\]|"(?:[^"\\]|\\.)*")\s+IN\s*\(', re.I)

    def _try_rewrite_if_expression(self, raw: str) -> str | None:
        """``IF a THEN b ELSEIF c THEN d ELSE e ENDIF`` -> ``F.when(a, b)
        .when(c, d).otherwise(e)``. Needs top-level THEN/ELSEIF/ELSE/ENDIF
        boundary detection while tracking quote, paren, AND nested-IF depth
        (a branch can itself contain a nested IF, whose own THEN/ELSE/ENDIF
        must not be mistaken for the outer one's)."""
        text = raw.strip()
        if not re.match(r"(?i)^IF\b", text):
            return None

        positions: list[tuple[str, int, int]] = []
        depth = 0
        if_depth = 1
        i = 2
        n = len(text)
        while i < n:
            ch = text[i]
            if ch in "'\"":
                j = i + 1
                while j < n and text[j] != ch:
                    j += 1
                i = j + 1
                continue
            if ch in "([":
                depth += 1
                i += 1
                continue
            if ch in ")]":
                depth -= 1
                i += 1
                continue
            if depth == 0:
                match = self._IF_TOKEN_RE.match(text, i)
                if match:
                    kw = match.group().upper()
                    if kw == "IF":
                        if_depth += 1
                    elif kw == "ENDIF":
                        # Whether this ENDIF is OURS depends on depth BEFORE
                        # closing it: depth 1 means we're about to close the
                        # outer block; depth 2+ closes a nested one instead.
                        is_ours = if_depth == 1
                        if_depth -= 1
                        if is_ours:
                            positions.append((kw, match.start(), match.end()))
                            break
                        i = match.end()
                        continue
                    if if_depth == 1:
                        positions.append((kw, match.start(), match.end()))
                    i = match.end()
                    continue
            i += 1

        if not positions or positions[-1][0] != "ENDIF":
            self.warnings.append(f"IF/THEN expression has no matching ENDIF; left untranslated: {raw!r}")
            return f"None  # TODO: unterminated IF: {raw}"

        whens: list[tuple[str, str]] = []
        otherwise_text: str | None = None
        has_else = False
        cursor = 2
        current_cond: str | None = None
        for kw, start, end in positions:
            if kw == "THEN":
                current_cond = text[cursor:start].strip()
                cursor = end
            elif kw in ("ELSEIF", "ELSE"):
                whens.append((current_cond or "", text[cursor:start].strip()))
                current_cond = None
                cursor = end
                if kw == "ELSE":
                    has_else = True
            elif kw == "ENDIF":
                value_text = text[cursor:start].strip()
                if has_else:
                    otherwise_text = value_text
                else:
                    whens.append((current_cond or "", value_text))

        if not whens:
            self.warnings.append(f"IF expression had no THEN clause; left untranslated: {raw!r}")
            return f"None  # TODO: malformed IF: {raw}"

        first_cond, first_val = whens[0]
        code = f"F.when({self._translate_expr(first_cond)}, {self._translate_expr(first_val)})"
        for cond, val in whens[1:]:
            code += f".when({self._translate_expr(cond)}, {self._translate_expr(val)})"
        if otherwise_text is not None:
            code += f".otherwise({self._translate_expr(otherwise_text)})"
        return code

    _KEYWORD_RE = re.compile(r"\b(?:AND|OR|NOT)\b", re.I)
    _KEYWORD_SUB = {"AND": "&&", "OR": "||", "NOT": "!"}

    def _normalise_keywords(self, text: str) -> str:
        """Word-form boolean operators (AND/OR/NOT) fold into symbol forms
        (&&/||/!) here, quote-aware, so _wrap_boolean_ops only handles one shape."""
        def repl(m): return self._KEYWORD_SUB[m.group().upper()]
        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end]); i = end; continue
            j = i
            while j < len(text) and text[j] != "'":
                j += 1
            out.append(self._KEYWORD_RE.sub(repl, text[i:j])); i = j
        return "".join(out)

    @staticmethod
    def _strip_redundant_outer_parens(text: str) -> str:
        """Repeatedly strip a `(...)` wrapping the ENTIRE text (not just its
        start): "(a > 1 && b > 2)" -> "a > 1 && b > 2". Leaves "(a) + (b)"
        alone — its first paren closes at index 2, not at the end."""
        t = text.strip()
        while t.startswith("(") and t.endswith(")"):
            depth = 0; i = 0; n = len(t); closed_early = False
            while i < n:
                ch = t[i]
                if ch == "'":
                    i = _py_string_literal_end(t, i); continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i != n - 1:
                        closed_early = True; break
                i += 1
            if closed_early or depth != 0:
                break
            t = t[1:-1].strip()
        return t

    def _normalise_literals(self, text: str) -> str:
        out: list[str] = []; i = 0
        while i < len(text):
            ch = text[i]
            if ch == '"':
                j = i + 1; buf: list[str] = []
                while j < len(text):
                    if text[j] == "\\" and j + 1 < len(text):
                        buf.append(text[j + 1]); j += 2; continue
                    if text[j] == '"':
                        break
                    buf.append(text[j]); j += 1
                literal = "".join(buf).replace("\\", "\\\\").replace("'", "\\'")
                out.append(f"'{literal}'"); i = j + 1
            elif ch == "'":
                j = i + 1
                while j < len(text) and text[j] != "'":
                    j += 1
                out.append(text[i : j + 1]); i = j + 1
            else:
                out.append(ch); i += 1
        return "".join(out)

    def _normalise_fields(self, text: str) -> str:
        out: list[str] = []; i = 0
        while i < len(text):
            if text[i] == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end]); i = end; continue
            if text[i] == "[":
                close = text.find("]", i)
                if close != -1:
                    out.append(self._field_ref(text[i + 1 : close])); i = close + 1; continue
            out.append(text[i]); i += 1
        return "".join(out)

    _ROW_OFFSET_RE = re.compile(r"^Row([+-]\d+)$", re.I)

    def _field_ref(self, inner: str) -> str:
        if ":" in inner:
            return self._multi_row_field_ref(inner)
        if inner.startswith("_Current") or inner.startswith("_"):
            self.warnings.append(f"Special field '[{inner}]' left as-is for review.")
        escaped = inner.replace("\\", "\\\\").replace("'", "\\'")
        return f"col('{escaped}')"

    def _multi_row_field_ref(self, inner: str) -> str:
        """``[Row-1:Field]``/``[Row+2:Field]`` -> F.lag/F.lead, when a
        MultiRowFormula emitter has supplied Window context. Placeholder
        substitution is needed for the SAME reason as expressions.py's LAG/
        LEAD: injecting raw "F.lag(...).over(...)" here would have it
        re-scanned by _rewrite_calls, which would mistake the bare "lag("
        for an unmapped Alteryx function and mangle it."""
        row_part, _, field = inner.partition(":")
        match = self._ROW_OFFSET_RE.match(row_part.strip())
        if not match or self._multi_row is None:
            self.warnings.append(
                f"Multi-row reference '[{inner}]' has no Snowpark equivalent outside a "
                "MultiRowFormula context; needs a Window spec (F.lag/F.lead) written by hand.")
            return f"None  # TODO multi-row: [{inner}]"

        offset = int(match.group(1))
        field_code = f"col({_py_str(field.strip())})"
        fn = "F.lag" if offset < 0 else "F.lead"
        partition = self._multi_row.get("partition_by")
        order_by = self._multi_row.get("order_by")
        if not order_by:
            order_by = "F.lit(1)"
            self.warnings.append(
                f"No deterministic row order was given for '[{inner}]'; used a placeholder "
                "Window.order_by(F.lit(1)). Alteryx used physical stream order (usually "
                "whatever the upstream Sort produced) — replace with the real ordering column(s).")
        window = f"Window{f'.partition_by({partition})' if partition else ''}.order_by({order_by})"
        resolved = f"{fn}({field_code}, {abs(offset)}).over({window})"
        placeholder = f"__MULTIROW_{len(self._multi_row_placeholders)}__"
        self._multi_row_placeholders[placeholder] = resolved
        return placeholder

    # --------------------------------------------------------------
    # THE precedence-critical pass: || / && must become parenthesised
    # `|` / `&`, recursively, or Python silently mis-groups them against
    # whatever comparison sits on either side.
    # --------------------------------------------------------------
    def _wrap_boolean_ops(self, text: str) -> str:
        for token, py_op in (("||", "|"), ("&&", "&")):
            segments = self._split_top_level(text, token)
            if segments is not None:
                return f" {py_op} ".join(f"({self._wrap_boolean_ops(s.strip())})" for s in segments)
        return text

    @staticmethod
    def _split_top_level(text: str, token: str) -> list[str] | None:
        """Split on every top-level occurrence of `token` (outside quotes
        and parens/brackets). None if it never occurs at depth 0."""
        parts: list[str] = []; depth = 0; i = 0; start = 0; found = False
        while i < len(text):
            ch = text[i]
            if ch == "'":
                i = _py_string_literal_end(text, i); continue
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif depth == 0 and text.startswith(token, i):
                parts.append(text[start:i]); i += len(token); start = i; found = True; continue
            i += 1
        if not found:
            return None
        parts.append(text[start:])
        return parts

    def _normalise_operators(self, text: str) -> str:
        out: list[str] = []; i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end]); i = end; continue
            # Compound comparison operators BEFORE the bare '=' rule, or '!='
            # would get its second char rewritten into '!=='.
            if text.startswith("!=", i) or text.startswith("<=", i) or text.startswith(">=", i) or text.startswith("==", i):
                out.append(text[i : i + 2]); i += 2; continue
            if ch == "=":
                # Alteryx '=' is equality (like SQL); Python's '=' is
                # assignment — without this, every equality check becomes a
                # SyntaxError at best.
                out.append("=="); i += 1; continue
            if ch == "!":
                # Prefix NOT -> '~', which (like |/&) binds tighter than
                # comparisons — emitted with a warning, not auto-wrapped
                # (unlike ||/&&, a prefix operator has no fixed-width right
                # boundary to safely auto-parenthesize in a lexical pass).
                self.warnings.append(
                    "Unary '!' emitted as '~'; verify the parenthesisation by hand — "
                    "'~' binds tighter than comparisons in Python, same trap as | and &.")
                out.append("~"); i += 1; continue
            out.append(ch); i += 1
        result = "".join(out)
        if "+" in result:
            self.warnings.append(
                "Expression uses '+'. Alteryx overloads it for string concatenation; "
                "Snowpark's Column '+' is numeric-only — use F.concat(...) if this is "
                "meant to join strings.")
        return result

    def _rewrite_calls(self, text: str) -> str:
        out: list[str] = []; i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end]); i = end; continue
            match = IDENT_RE.match(text, i)
            if match:
                name = match.group(); k = match.end()
                while k < len(text) and text[k].isspace():
                    k += 1
                if k < len(text) and text[k] == "(":
                    close = self._match_paren(text, k)
                    if close == -1:
                        self.warnings.append(f"Unbalanced parentheses near '{name}('.")
                        out.append(text[i:]); break
                    raw_args = self._split_args(text[k + 1 : close])
                    args = [self._rewrite_calls(a).strip() for a in raw_args]
                    out.append(self._emit_call(name, args)); i = close + 1; continue
                out.append(name); i = match.end(); continue
            out.append(ch); i += 1
        return "".join(out)

    def _emit_call(self, name: str, args: list[str]) -> str:
        handler = self.functions.get(name.lower())
        if handler is None:
            self.warnings.append(
                f"Unmapped function '{name}' passed through unchanged; confirm the "
                f"Snowpark equivalent (usually snowflake.snowpark.functions.{name.lower()}).")
            return f"F.{name.lower()}({', '.join(args)})"
        try:
            return handler(args)
        except (IndexError, ValueError) as exc:
            self.warnings.append(f"Could not translate '{name}': {exc}")
            return f"F.{name.lower()}({', '.join(args)})"

    @staticmethod
    def _match_paren(text: str, start: int) -> int:
        depth = 0; i = start
        while i < len(text):
            ch = text[i]
            if ch == "'":
                i = _py_string_literal_end(text, i) - 1
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    @staticmethod
    def _split_args(text: str) -> list[str]:
        args: list[str] = []; depth = 0; current: list[str] = []; i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
                current.append(text[i:end]); i = end; continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                args.append("".join(current)); current = []; i += 1; continue
            current.append(ch); i += 1
        if current or args:
            args.append("".join(current))
        return args

    def _build_function_map(self) -> dict[str, Callable[[list[str]], str]]:
        def simple(fn_name): return lambda a: f"F.{fn_name}({', '.join(a)})"

        def iif(a):
            if len(a) < 3:
                raise ValueError("IIF expects 3 arguments")
            return f"F.iff({a[0]}, {a[1]}, {a[2]})"

        def substring(a):
            start = a[1].strip()
            try:
                shifted = str(int(start) + 1)
            except ValueError:
                shifted = f"({start}) + 1"
            if len(a) >= 3:
                return f"F.substring({a[0]}, {shifted}, {a[2]})"
            return f"F.substring({a[0]}, {shifted})"

        def datetime_diff(a):
            unit = a[2].strip().strip("'").strip('"')
            return f"F.datediff('{unit}', {a[1]}, {a[0]})"

        def datetime_add(a):
            unit = a[2].strip().strip("'").strip('"')
            return f"F.dateadd('{unit}', F.lit({a[1]}), {a[0]})"

        def isin(a):
            # __ISIN__(value, item1, item2, ...) synthesized by
            # _IN_OPERATOR_RE. A Column (from a [Field] ref, so by now a
            # `col(...)` call) needs .isin(...) — Python's native `in`
            # doesn't work on Column. A single-item list needs a trailing
            # comma or `("x")` collapses to just "x", turning membership
            # into an unrelated substring check.
            value, items = a[0], a[1:]
            if value.startswith("col("):
                return f"{value}.isin({', '.join(items)})"
            trailing = "," if len(items) == 1 else ""
            return f"({value} in ({', '.join(items)}{trailing}))"

        return {
            "col": lambda a: f"col({', '.join(a)})",  # already-final text; not re-wrapped
            "__isin__": isin, "iif": iif,
            "isnull": lambda a: f"{a[0]}.is_null()",
            "coalesce": simple("coalesce"), "trim": simple("trim"),
            "trimleft": simple("ltrim"), "trimright": simple("rtrim"),
            "uppercase": simple("upper"), "lowercase": simple("lower"), "length": simple("length"),
            "substring": substring,
            "left": lambda a: f"F.substring({a[0]}, 1, {a[1]})",
            "right": lambda a: f"F.substring({a[0]}, -({a[1]}))",
            "contains": lambda a: f"{a[0]}.contains({a[1]})",
            "startswith": lambda a: f"{a[0]}.startswith({a[1]})",
            "endswith": lambda a: f"{a[0]}.endswith({a[1]})",
            "abs": simple("abs"), "round": simple("round"),
            "datetimediff": datetime_diff, "datetimeadd": datetime_add,
            "datetimetoday": lambda a: "F.current_date()",
            "datetimenow": lambda a: "F.current_timestamp()",
        }


def _collapse_whitespace(text: str) -> str:
    out: list[str] = []; i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            end = _py_string_literal_end(text, i)
            out.append(text[i:end]); i = end; continue
        if ch.isspace():
            out.append(" ")
            while i < len(text) and text[i].isspace():
                i += 1
            continue
        out.append(ch); i += 1
    return "".join(out)


def snowpark_var(tool: Tool, anchor: str = "Output") -> str:
    base = f"df{tool.tool_id}_{_slug(tool.kind)}"
    if anchor and anchor.lower() not in ("output", ""):
        return f"{base}_{_slug(anchor)}"
    return base


def _only(upstream: dict[str, str]) -> str:
    for value in upstream.values():
        if value:
            return value
    return "MISSING_INPUT"


def _py_str(text: str) -> str:
    """A Python double-quoted string literal for arbitrary text."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
```

### 8.2 The emitter pattern — representative examples

Every Snowpark emitter mirrors its SQL counterpart's XML-parsing logic
exactly (same `_text`/`_attr`/`_attr_flag` calls, same config paths) — only
the *rendered output shape* differs (a DataFrame method chain instead of a
`SELECT`). Below are enough representative emitters to see the pattern
precisely; the remaining ~18 tools (Join, Summarize, Sort, Unique, Union,
Sample, Append Fields, Running Total, Rank, Tile, Transpose, Cross Tab,
Dynamic Rename, Multi-Field Formula, RegEx) follow the exact same
"read the same XML paths as §6, render as `.method()` calls instead of
`SELECT`" pattern — cross-reference each one's XML shape in §6 and mirror
the corresponding SQL emitter's structure.

```python
def emit_input(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    config = tool.config
    raw = _text(config, "File") or tool.annotation or "UNKNOWN_SOURCE"
    kind, value = _classify_source(raw)
    var = snowpark_var(tool)
    if kind == "table":
        ctx.sources.append(value)
        line = f'{var} = session.table("{value}")'
    elif kind == "query":
        ctx.sources.append(f"(inline query) {value[:80]}")
        ctx.flag(tool, "info", "Input carried an inline SQL query; embedded via session.sql(...).")
        escaped = value.replace('"""', '\\"\\"\\"')
        line = f'{var} = session.sql("""{escaped}""")'
    else:
        basename = re.split(r"[\\/]", value)[-1]
        table = _slug(basename.rsplit(".", 1)[0]).upper()
        ctx.sources.append(f"{value}  ->  needs landing table (suggested: RAW.{table})")
        ctx.flag(tool, "review", f"File input '{value}' has no warehouse equivalent. "
                  f"Land it as a table (suggested RAW.{table}) or point at the system of record.")
        line = f'{var} = session.table("RAW.{table}")  # SOURCE FILE: {value}'
    return [(var, line)]


def emit_filter(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "Custom")
    if mode.lower() == "simple":
        field_name = _text(config, "Simple/Field")
        operator = _text(config, "Simple/Operator", "=")
        operand = _text(config, "Simple/Operands/Operand")
        expression = _build_simple_filter_expression(field_name, operator, operand)
    else:
        expression = _text(config, "Expression")

    result = ctx.translator.translate(expression)
    for warning in result.warnings:
        ctx.flag(tool, "review", warning)

    predicate = result.code
    true_var = snowpark_var(tool, "True")
    false_var = snowpark_var(tool, "False")
    # Alteryx sends NULL-predicate rows to the False anchor — same rule as
    # the SQL emitter, expressed with F.coalesce/~ instead of COALESCE/NOT.
    true_line = f"{true_var} = {src}.filter({predicate})"
    false_line = f"{false_var} = {src}.filter(~F.coalesce({predicate}, F.lit(False)))"
    return [(true_var, true_line), (false_var, false_line)]


def emit_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    fields = list(config.iterfind(".//FormulaField")) if config is not None else []
    var = snowpark_var(tool)
    if not fields:
        return [(var, f"{var} = {src}")]
    lines = []
    current = src
    for index, ff in enumerate(fields, start=1):
        target = ff.get("field", f"NewField{index}")
        result = ctx.translator.translate(ff.get("expression", ""))
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{target}: {warning}")
        # Unlike raw SQL's 'SELECT *, expr AS target' (duplicate-column risk
        # unless schema known), with_column() replaces an existing column of
        # the same name in place — NO schema-awareness dependency here.
        escaped = target.replace("\\", "\\\\").replace('"', '\\"')
        step_var = var if index == len(fields) else f"{var}_s{index}"
        lines.append((step_var, f'{step_var} = {current}.with_column("{escaped}", {result.code})'))
        current = step_var
    return lines


def emit_text_to_columns(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Uses F.builtin() for STRTOK/REGEXP_INSTR/SUBSTR rather than guessing
    at a direct Python wrapper's argument order/signature — builtin() calls
    the IDENTICAL underlying Snowflake SQL function the SQL target uses."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    field = _text(config, "Field")
    root_name = _text(config, "RootName") or "Col"
    delims = _attr(config, "Delimeters") or ","
    num_fields_raw = _attr(config, "NumFields")
    num_fields = int(num_fields_raw) if num_fields_raw.isdigit() else 0
    error_handling = _text(config, "ErrorHandling", "Last")

    if not field or num_fields < 1:
        ctx.flag(tool, "blocker",
            "Text To Columns has no Field/NumFields configured, or is in 'Split to Rows' "
            "mode (only 'Split to Columns' mode is translated here). Passed the row "
            "through unchanged.")
        return [(var, f"{var} = {src}")]

    char_class = _regex_char_class(delims)
    field_col = f"col({_py_str(field)})"

    def token_expr(i):
        return f'F.builtin("strtok")({field_col}, {_py_str(delims)}, F.lit({i}))'

    def remainder_expr(skip):
        pos = (f'F.builtin("regexp_instr")({field_col}, {_py_str("[" + char_class + "]")}, '
               f"F.lit(1), F.lit({skip}), F.lit(1))")
        return f'F.when({pos} == 0, F.lit(None)).otherwise(F.builtin("substr")({field_col}, {pos}))'

    lines = []
    current = src
    for i in range(1, num_fields + 1):
        target = f"{root_name}{i}"
        expr = remainder_expr(num_fields - 1) if (i == num_fields and num_fields > 1
                and error_handling.lower() == "last") else token_expr(i)
        step_var = var if i == num_fields else f"{var}_s{i}"
        lines.append((step_var, f'{step_var} = {current}.with_column({_py_str(target)}, {expr})'))
        current = step_var
    return lines


def emit_datetime(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Shares _translate_datetime_tool_format with the SQL emitter (§6.6) —
    same format-mask vocabulary, same TO_DATE/TO_TIMESTAMP/TO_CHAR choice,
    called via F.builtin()."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    is_from = _attr_flag(config, "IsFrom")
    input_field = _text(config, "InputFieldName")
    output_field = _text(config, "OutputFieldName") or input_field
    alteryx_format = _text(config, "Format")
    if not input_field or not alteryx_format:
        return [(var, f"{var} = {src}")]

    sql_format, has_time = _translate_datetime_tool_format(alteryx_format)
    field_col = f"col({_py_str(input_field)})"
    if is_from:
        expr = f'F.builtin("to_char")({field_col}, {_py_str(sql_format)})'
    else:
        fn = "to_timestamp" if has_time else "to_date"
        expr = f'F.builtin("{fn}")({field_col}, {_py_str(sql_format)})'
    return [(var, f'{var} = {src}.with_column({_py_str(output_field)}, {expr})')]


def emit_generate_rows(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Generate Rows has NO Snowpark DataFrame equivalent — there is no
    recursive-DataFrame primitive, only recursive SQL. Rather than a
    blocker, this reuses the SQL target's own WITH RECURSIVE emitter almost
    verbatim: register the upstream DataFrame as a temp view so raw SQL can
    see it, run the same recursive CTE via session.sql(), hand the result
    back into the Snowpark chain. A hybrid, but a working one — SQL and
    Snowpark share one engine underneath."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) or "GeneratedValue"
    quoted_target = _quote_alias(target)
    bare_target_re = re.compile(r"\b" + re.escape(target) + r"\b")
    cond_expr = bare_target_re.sub(f"[{target}]", _text(config, "Expression_Cond"))
    loop_expr = bare_target_re.sub(f"[{target}]", _text(config, "Expression_Loop"))
    init_expr = _text(config, "Expression_Init")

    sql_translator = ExpressionTranslator(dialect="snowflake")
    init_result = sql_translator.translate(init_expr)
    cond_result = sql_translator.translate(cond_expr)
    loop_result = sql_translator.translate(loop_expr)
    for label, result in (("init", init_result), ("condition", cond_result), ("loop", loop_result)):
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{target} ({label} expression): {warning}")

    view_name = f"__gen_rows_input_{tool.tool_id}"
    cte_id = f"gen_rows_{tool.tool_id}"
    recursive_select = (
        f"SELECT {cte_id}.* EXCLUDE ({quoted_target}), ({loop_result.sql}) AS {quoted_target}\n"
        f"            FROM {cte_id}"
    )
    sql_text = (
        f"WITH RECURSIVE {cte_id} AS (\n"
        f"    SELECT * FROM (\n        SELECT {view_name}.*, ({init_result.sql}) AS {quoted_target}\n"
        f"        FROM {view_name}\n    ) _init\n    WHERE ({cond_result.sql})\n    UNION ALL\n"
        f"    SELECT * FROM (\n        {recursive_select}\n    ) _next\n    WHERE ({cond_result.sql})\n)\n"
        f"SELECT * FROM {cte_id}"
    )
    escaped_sql = sql_text.replace('"""', '\\"\\"\\"')
    return [
        (f"{var}_view", f'{src}.create_or_replace_temp_view({_py_str(view_name)})'),
        (var, f'{var} = session.sql("""{escaped_sql}""")'),
    ]


def emit_output(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    var = snowpark_var(tool)
    destination = output_destination(tool)
    ctx.targets.append(destination)
    line = f"{var} = {src}.write.mode(\"overwrite\").save_as_table({_py_str(destination)})"
    return [(var, line)]
```

### 8.3 Orchestration and script rendering

```python
SNOWPARK_EMITTERS = {
    "Input": emit_input, "TextInput": emit_text_input, "Select": emit_select,
    "Filter": emit_filter, "Formula": emit_formula, "Join": emit_join,
    "Summarize": emit_summarize, "Sort": emit_sort, "Unique": emit_unique,
    "Union": emit_union, "Sample": emit_sample, "AppendFields": emit_append_fields,
    "RunningTotal": emit_running_total, "Rank": emit_rank, "Tile": emit_tile,
    "Transpose": emit_transpose, "CrossTab": emit_cross_tab, "DynamicRename": emit_dynamic_rename,
    "MultiFieldFormula": emit_multi_field_formula, "MultiRowFormula": emit_multi_row_formula,
    "GenerateRows": emit_generate_rows, "TextToColumns": emit_text_to_columns,
    "DateTime": emit_datetime, "RegEx": emit_regex, "Output": emit_output,
}


def _snowpark_passthrough(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = _only(upstream) or "MISSING_INPUT"
    var = snowpark_var(tool)
    ctx.flag(tool, "blocker",
        f"No Snowpark emitter for '{tool.kind}' (only {', '.join(SUPPORTED_SNOWPARK_KINDS)} "
        "are covered here). Passed the DataFrame through unchanged — logic here must be written by hand.")
    return [(var, f"{var} = {src}  # TODO: {tool.kind} not translated")]


@dataclass
class CompiledSnowpark:
    workflow: Workflow
    code: str
    lineage: str
    report: str
    issues: list[Issue] = field(default_factory=list)
    coverage: float = 0.0


def compile_workflow_snowpark(workflow: Workflow) -> CompiledSnowpark:
    """Same DAG-walking shape as cli.compile_workflow, producing sequential
    Python lines (one DataFrame variable per tool) instead of CTEs."""
    translator = SnowparkExpressionTranslator()
    ctx = EmitContext(workflow=workflow, translator=translator)
    outputs: dict[tuple[str, str], str] = {}
    lines: list[tuple[str, str]] = []
    translated_tools = 0

    for tool_id in workflow.topological_order():
        tool = workflow.tools[tool_id]
        upstream: dict[str, str] = {}
        for anchor, edges in workflow.inputs_for(tool_id).items():
            for index, edge in enumerate(edges):
                key = anchor if index == 0 else f"{anchor}_{index + 1}"
                resolved = outputs.get((edge.origin_id, edge.origin_anchor))
                if resolved is None:
                    resolved = outputs.get((edge.origin_id, "Output"))
                if resolved:
                    upstream[key] = resolved

        emitter = SNOWPARK_EMITTERS.get(tool.kind)
        if emitter is None:
            emitted = _snowpark_passthrough(tool, upstream, ctx)
        else:
            emitted = emitter(tool, upstream, ctx)
            translated_tools += 1

        lines.extend(emitted)
        produced = {name for name, _ in emitted}
        for anchor in tool.output_anchors():
            candidate = snowpark_var(tool, anchor)
            outputs[(tool.tool_id, anchor)] = candidate if candidate in produced else emitted[-1][0]
        outputs.setdefault((tool.tool_id, "Output"), emitted[-1][0])

    total = len(workflow.tools) or 1
    coverage = 100.0 * translated_tools / total
    code = _render_snowpark_script(workflow, lines)
    lineage = _render_lineage(workflow)  # reused directly from cli.py — pure structure, no target-specific logic
    report = _render_report(workflow, ctx, coverage, translated_tools, emitters=SNOWPARK_EMITTERS)
    return CompiledSnowpark(workflow=workflow, code=code, lineage=lineage, report=report,
                            issues=ctx.issues, coverage=coverage)


def _render_snowpark_script(workflow: Workflow, lines: list[tuple[str, str]]) -> str:
    header = (
        f'"""Generated from: {workflow.path.name}\nWorkflow: {workflow.name}\n\n'
        f"Proof-of-concept Snowpark output ({', '.join(SUPPORTED_SNOWPARK_KINDS)} only).\n"
        "REVIEW BEFORE RUNNING. See the accompanying issues for open items.\n\"\"\"\n\n"
        "from snowflake.snowpark import Session, Window\n"
        "from snowflake.snowpark.functions import col\n"
        "import snowflake.snowpark.functions as F\n\n"
        "# TODO: configure your own session — see\n"
        "# https://docs.snowflake.com/en/developer-guide/snowpark/python/creating-session\n"
        "session = Session.builder.configs({...}).create()\n\n"
    )
    if not lines:
        return header + "# No tools found in workflow.\n"
    return header + "\n".join(code for _, code in lines) + "\n"
```

**Note:** `snowpark.py` imports `_render_lineage`/`_render_report` from
`cli.py` — this works with no circular-import problem because `cli.py`
never imports `snowpark.py` at module level (only inside `convert_file`, as
a deferred import, since Snowpark isn't a core dependency of the CLI).

---

## 9. `app.py` — Streamlit UI, full source

```python
"""Minimal UI for alteryx_migrate: upload a .yxmd file, get Language/Report/Lineage back."""
import tempfile
from pathlib import Path

import streamlit as st

from alteryx_migrate.cli import compile_workflow
from alteryx_migrate.emitters import SUPPORTED_KINDS
from alteryx_migrate.parser import parse_workflow
from alteryx_migrate.snowpark import SUPPORTED_SNOWPARK_KINDS

st.set_page_config(page_title="AlteryxMigrate", layout="wide")
st.title("AlteryxMigrate")
st.caption("Alteryx workflow -> SQL / Snowpark migration tool")

with st.expander("What this can and can't convert"):
    st.markdown(f"""
**Dialects:** Snowflake and Oracle both have real, independently-translated SQL
(not a shared best-effort guess) — window functions, string/date functions,
`SELECT * EXCLUDE` vs. Oracle's lack of it, `LISTAGG ... WITHIN GROUP`, etc.

**Tier 1 — converts today ({len(SUPPORTED_KINDS)} tools):** {", ".join(SUPPORTED_KINDS)}.

**Tier 2 — needs live data, not just structure:** Cross Tab / Dynamic Rename
*without* a cached schema in the file, Dynamic Select.

**Tier 3 — a real ceiling, not a todo:**
- **Macros** — currently detected and flagged, not inlined.
- **Spatial tools** (Buffer, Distance, Spatial Match) — no faithful SQL equivalent.
- **Predictive / R / Python / Reporting tools** — execute code or render documents.
- **Control-flow tools** (Block Until Done, Detour) — procedural.

**Snowpark target:** {len(SUPPORTED_SNOWPARK_KINDS)} of {len(SUPPORTED_KINDS)} SQL tools have
Snowpark parity ({", ".join(SUPPORTED_SNOWPARK_KINDS)}).
""")

uploaded = st.file_uploader("Upload a .yxmd or .yxmc file", type=["yxmd", "yxmc"])
target_label = st.radio("Output target", ["SQL", "Snowpark Python"], horizontal=True)
target = "snowpark" if target_label.startswith("Snowpark") else "sql"

if target == "sql":
    dialect_label = st.radio("Target SQL dialect", ["Snowflake", "Oracle"], horizontal=True)
    dialect = dialect_label.lower()
    quoted = st.checkbox("Quote identifiers")
else:
    st.caption(f"Snowpark output is Snowflake-only and covers {len(SUPPORTED_SNOWPARK_KINDS)} of "
        f"{len(SUPPORTED_KINDS)} tools (see above) — everything else passes through with a "
        "TODO, same as an unsupported tool in the SQL path.")
    dialect, quoted = "snowflake", False

if uploaded and st.button("Convert", type="primary"):
    with tempfile.NamedTemporaryFile(suffix=Path(uploaded.name).suffix, delete=False) as tmp:
        tmp.write(uploaded.getvalue())
        tmp_path = Path(tmp.name)

    try:
        workflow = parse_workflow(tmp_path)
        if target == "snowpark":
            from alteryx_migrate.snowpark import compile_workflow_snowpark
            compiled = compile_workflow_snowpark(workflow)
        else:
            compiled = compile_workflow(workflow, dialect=dialect, quote_identifiers=quoted)
    except Exception as exc:
        st.error(f"Failed to convert: {exc}")
    else:
        col1, col2 = st.columns(2)
        col1.metric("Coverage", f"{compiled.coverage:.0f}%")
        col2.metric("Blockers", sum(1 for i in compiled.issues if i.severity == "blocker"))

        if target == "snowpark":
            language_code, language_lang, language_ext = compiled.code, "python", "py"
        else:
            language_code, language_lang, language_ext = compiled.sql, "sql", "sql"

        language_tab, report_tab, lineage_tab = st.tabs(["Language", "Report", "Lineage"])
        with language_tab:
            st.code(language_code, language=language_lang)
            st.download_button(f"Download .{language_ext}", language_code,
                file_name=f"{workflow.name}.{language_ext}")
        with report_tab:
            st.markdown(compiled.report)
            st.download_button("Download report.md", compiled.report, file_name=f"{workflow.name}_report.md")
        with lineage_tab:
            st.markdown(compiled.lineage)
    finally:
        tmp_path.unlink(missing_ok=True)
```

**Key design points:**
- The "What this can and can't convert" copy uses `len(SUPPORTED_KINDS)` /
  `len(SUPPORTED_SNOWPARK_KINDS)` computed live from the actual dispatch
  dicts, never hardcoded — so the UI text can never silently drift out of
  sync with what the code actually supports.
- Both targets render into the **same three tabs** (Language / Report /
  Lineage), with the first tab's language/extension switched based on
  `target` — this required `CompiledSnowpark` to carry its own
  `report`/`lineage` fields (via `_render_report`/`_render_lineage` reuse,
  §8.3), not just `code`, so both paths produce a uniformly-shaped result
  object.
- The Snowpark import is deferred (inside the button handler, not at module
  top) to keep it optional — same reasoning as `cli.py`'s deferred import.

---

## 10. Testing philosophy and structure

Two test files, one per target, sharing the same overall approach:
`tests/test_alteryx_migrate.py` (SQL) and `tests/test_snowpark.py`
(Snowpark). Both import directly from the package (`sys.path.insert(0,
str(Path(__file__).resolve().parents[1]))` at the top, no installed
package needed) and share a `tool_with_config(kind, xml, tool_id="1",
cached_output_schema=None, cached_output_source=None)` helper that builds a
`Tool` from a raw XML config string via `lxml.etree.fromstring`, plus a
`ctx_for(dialect="snowflake")` helper building a fresh `EmitContext`.

**The methodology that mattered most: real-file-driven testing, not just
synthetic unit tests.** Throughout this project, real Alteryx workflows
were downloaded from public GitHub repos (community "Alteryx Weekly
Challenge" solution repos are a good source — small, self-contained,
diverse tool usage) and run through both targets to find bugs synthetic
test cases wouldn't surface. Every single non-obvious XML shape documented
in §6/§8 above — Filter's real Simple-mode nesting, MultiRowFormula's
`OtherRows` field, Text To Columns' `Delimeters` typo, DateTime's
letter-token format vocabulary, CrossTab's `source`-attribute-encoded
header values — was found this way, not from documentation alone. **Before
implementing a new tool, find or verify against a real downloaded workflow
containing that tool before writing the emitter** — this project hit
multiple cases where the documented/assumed XML shape and the real shape
disagreed.

Representative test pattern (SQL side):

```python
def test_multi_row_formula_emits_lag():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>RunningTotal</CreateField_Name>
          <Expression>[Row-1:RunningTotal] + [Amount]</Expression>
        </Configuration>
    """)
    ctes = emit_multi_row_formula(tool, {"Input": "src"}, ctx_for())
    body = ctes[0][1]
    assert "LAG(RunningTotal, 1) OVER (ORDER BY 1)" in body
    assert "AS RunningTotal" in body


def test_filter_simple_mode_reads_nested_schema():
    # Regression: Field/Operator/Operand are nested under <Simple> (Operand
    # itself under <Simple><Operands>), not flat under <Configuration> — a
    # real downloaded workflow's Simple-mode Filter exposed this producing
    # `col('') ==` (empty field, empty operand) before the fix.
    tool = tool_with_config("Filter", """
        <Configuration>
          <Mode>Simple</Mode>
          <Simple>
            <Operator>&lt;</Operator>
            <Field>Distance</Field>
            <Operands><Operand>400000</Operand></Operands>
          </Simple>
        </Configuration>
    """)
    body = emit_filter(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "Distance < 400000" in body
```

Representative test pattern (Snowpark side — the precedence-critical case):

```python
def test_pipe_pipe_wraps_both_sides_in_parens():
    # Python's | binds TIGHTER than comparisons — without explicit parens,
    # `a > 1 | b > 2` parses as `a > (1 | b) > 2`. Single highest-value
    # assertion in this file.
    assert tx("[A] > 1 || [B] > 2").code == "(col('A') > 1) | (col('B') > 2)"
```

**Coverage weighting.** The expression-translation cases (both files) are
the ones worth the most scrutiny — they encode every semantic trap listed
in §4/§8's opening tables. Emitter tests come second (one XML-shape
regression per real bug found). At the end of this project: 151 tests
total, all passing.

**A three-layer verification loop used throughout, not just at the end:**
1. Unit tests (pytest) for each new emitter/translation rule.
2. `ast.parse()` on every generated Snowpark script (syntax validity) —
   cheap, catches a whole class of "looks right, doesn't parse" bugs
   immediately.
3. Actual execution where practical: the recursive-CTE SQL from Generate
   Rows was run for real in DuckDB; Snowpark's operator-precedence logic
   was checked with a tiny `FakeCol` stand-in class simulating `Column.
  __gt__`/`__and__`/`__or__` semantics without needing a real Snowflake
   connection.

---

## 11. What's not built

Applies identically to **both** output targets — Snowpark's coverage tracks
SQL's 1:1 except where noted. Not included below: **Cross Tab** and
**Dynamic Rename**, which *are* built but need Alteryx's cached output
schema present in the file — a data-availability condition on an
implemented tool, not an unbuilt one.

| Tool | What it does | Potential build | Status |
|---|---|---|---|
| Dynamic Select (`FieldTypes` mode) | Selects fields dynamically by runtime *type*. | Needs field **types** tracked through `known_schema`, not just names — an architecture extension. | Not built. |
| Dynamic Select (`Formula` mode) | Selects fields dynamically by evaluating a predicate against each field *name*. | A small compile-time expression evaluator for the FieldName-predicate subset. | Not built. |
| Create Points | Combines two numeric fields into one spatial point object. Real config verified: `<Fields fieldX="Lon" fieldY="Lat"/><Mode>Double</Mode>`. | `ST_MAKEPOINT(lon, lat)` — Snowflake has this natively. | Not built. Snowflake's `GEOGRAPHY` type computes geodesic (WGS84) distance by default; needs validation against real Alteryx spatial output before trusting numbers. |
| Find Nearest | Nearest-neighbor match between two point sets. Real config verified: `<Target SpatialObj="Centroid"/><Universe SpatialObj="Centroid"/><HowMany value="1"/><MaxDistance value="10000"/><MaxDistanceUnits>Miles</MaxDistanceUnits>`. | `ST_DISTANCE(a, b)` + `QUALIFY ROW_NUMBER() OVER (PARTITION BY source ORDER BY distance) <= HowMany`, filtered by `MaxDistance`. | Not built. Same geodesic-vs-Alteryx-engine caveat. |
| Buffer | Expands a spatial object by a distance. | `ST_BUFFER(geom, distance)` — native. | Not built, XML shape unverified. |
| Distance | Distance between two spatial objects. | `ST_DISTANCE(a, b)`. | Not built, XML shape unverified. |
| Spatial Match | Joins on spatial relationship (contains/intersects/within). | `ST_CONTAINS`/`ST_INTERSECTS`/`ST_DWITHIN`, per mode. | Not built, XML shape unverified. |
| Predictive / R / Python tools | Fit/score a model, or execute arbitrary code. | — | **Not possible.** Not a data transformation. |
| Reporting tools (Report Text, Render, Layout, Email, Interactive Chart) | Render a document/image or send a message. | — | **Not possible.** Output is a document/side-effect, not a data transform. |
| Control-flow tools (Block Until Done, Detour, Conditional Runner) | Procedural branching of the workflow itself. | — | **Not possible under this architecture.** Breaks the "one DAG -> one deterministic output" assumption every emitter is built on. |
| Macros (`.yxmc` referenced from a parent) | Reusable sub-workflows, including iterative/batch macros. | Parse the referenced `.yxmc`, splice its tool graph into the parent DAG at the macro's position — map the macro's own Input/Output tools to the parent connection's anchors. | **Buildable, not a hard ceiling** — a real, bounded feature, unlike the spatial/predictive/reporting/control-flow rows above. Deprioritized, not attempted; needs real `.yxmc` files to verify the macro-boundary XML shape before implementing (same "verify before building" discipline as everything else). |

---

## 12. Recommended build order

1. **`parser.py`** first, standalone, tested against a handful of real
   `.yxmd` files pulled from public sources (search "alteryx weekly
   challenge solution .yxmd github" for a large supply of small, varied,
   real workflows — this was the primary source throughout this project).
   Verify topological sort handles a Filter's two branches feeding one
   downstream Union correctly (the indegree-double-decrement case in §3).
2. **`expressions.py`** next, fully unit-tested against the trap table in
   §4 before touching any emitter. Get Snowflake dialect solid first, then
   layer Oracle on top (`_oracle_functions()`), since the two dialects
   diverge in real, tricky ways (DATEDIFF/DATEADD don't exist in Oracle at
   all; `SELECT * EXCLUDE` is Snowflake-only; regex backslash-escaping is
   opposite between the two).
3. **`emitters.py`**, tool by tool, roughly in this order (matches
   real-world frequency — build the common core first):
   `Input, TextInput, Select, Filter, Formula` → `Join, Summarize, Sort,
   Unique, Union, Sample` → `MultiRowFormula, MultiFieldFormula,
   RunningTotal, Rank, Tile` → `RegEx, TextToColumns, DateTime,
   AppendFields` → `Transpose, CrossTab, DynamicRename, DynamicSelect,
   GenerateRows` (the schema-dependent and structurally-unusual ones last).
   **For every tool: find a real downloaded workflow containing it before
   writing the emitter, don't rely on documentation alone.**
4. **`cli.py`** once ~10-15 tools exist — enough to compile something real
   end-to-end and manually inspect the generated SQL.
5. **Schema awareness** (`known_schema`, `_add_or_overwrite_column`,
   `_propagate_schema`, §5) as its own dedicated pass once the basic
   emitters work — this is a cross-cutting concern touched by nearly every
   emitter, so it's better retrofitted deliberately than bolted on
   piecemeal per-tool.
6. **`snowpark.py`** only after the SQL side is solid — build the
   translator (§8.1) first and unit-test the operator-precedence wrapping
   exhaustively before writing a single emitter, since that's the
   single highest-risk correctness surface on this target. Then port
   emitters roughly in the same order as step 3, reusing each SQL emitter's
   XML-parsing logic verbatim and only changing the render shape.
7. **`app.py`** last — thin UI layer, straightforward once both
   `compile_workflow`/`compile_workflow_snowpark` exist and return a
   `Compiled`/`CompiledSnowpark` with matching `.report`/`.lineage` shapes.
8. **Docs and gap analysis** (this file's own §11 pattern) as an ongoing
   practice, not a one-time deliverable — re-audit tool counts and the
   gaps table every time coverage changes, since a stale "X of Y tools
   supported" claim in a UI or README is worse than no claim at all.

At every step: **prefer finding real files over writing synthetic test
fixtures for anything that has to match Alteryx's actual undocumented XML
shape.** Synthetic fixtures encode whatever the implementer *assumed* the
shape was — which, repeatedly in this project, was wrong in some specific,
non-obvious way that only a real file exposed.
