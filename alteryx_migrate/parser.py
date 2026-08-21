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
            # TextBox is a canvas note with no input/output anchors at all
            # (real-world workflows are full of them). BrowseV2 is a
            # preview/debug sink: it has an input but nothing ever reads its
            # output. Neither has logic to hand-convert, so counting them as
            # "manual" blockers was pure noise inflating every blocker count
            # and deflating coverage on real workflows.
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
