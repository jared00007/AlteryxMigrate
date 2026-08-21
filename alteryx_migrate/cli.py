"""Compile a parsed workflow into SQL, a lineage diagram, and a coverage report."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .emitters import (
    EMITTERS,
    SUPPORTED_KINDS,
    EmitContext,
    Issue,
    cte_name,
    emit_passthrough,
    output_destination,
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
        ctx.issues.append(Issue(
            tool="(workflow)",
            severity="blocker",
            message=(
                f"--dialect {dialect} is not yet implemented (supported: "
                f"{', '.join(sorted(IMPLEMENTED_DIALECTS))}); every function and emitter "
                "below uses Snowflake syntax regardless of this flag. Review every "
                "expression by hand before running on this engine."
            ),
        ))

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
    # RECURSIVE applies to the whole WITH clause, not per-CTE, so one
    # Generate Rows tool anywhere in the workflow flips it for everything.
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
        f"# Conversion report — {workflow.name}",
        "",
        f"**Source file:** `{workflow.path.name}`  ",
        f"**Tools:** {len(workflow.tools)}  |  **Connections:** {len(workflow.edges)}  ",
        f"**Automated coverage:** {coverage:.0f}% ({translated}/{len(workflow.tools)} tools)",
        "",
        "## Tool inventory",
        "",
        "| Tool | Count | Status |",
        "|---|---:|---|",
    ]
    for kind, count in kinds.most_common():
        status = "converted" if kind in emitters else "**manual**"
        lines.append(f"| {kind} | {count} | {status} |")

    if unsupported:
        lines += ["", "## Needs hand-conversion", ""]
        for kind, count in sorted(unsupported.items()):
            lines.append(f"- **{kind}** ×{count}")

    for severity, title in (("blocker", "Blockers"), ("review", "Review before running"),
                            ("info", "Notes")):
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
        "",
        "## Validation checklist",
        "",
        "Run these against the Alteryx output before signing off:",
        "",
        "1. Row count matches, per output.",
        "2. Column-level checksums on every numeric field (`SUM`, `SUM(ABS())`).",
        "3. Null counts per column.",
        "4. Distinct counts on all join keys, before and after each join.",
        "5. Spot-check 20 rows at the extremes (max, min, most recent).",
        "",
    ]
    return "\n".join(lines)


def convert_file(path: Path, out_dir: Path, dialect: str, quoted: bool, target: str = "sql"):
    workflow = parse_workflow(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = path.stem

    if target == "snowpark":
        from .snowpark import compile_workflow_snowpark  # deferred: PoC module, not a core dependency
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
    # nargs="*" (not "+"): --list-supported is documented as usable on its
    # own, with no input files, so "inputs" can't be unconditionally required.
    parser.add_argument("inputs", nargs="*", help=".yxmd files or directories to convert")
    parser.add_argument("-o", "--out", default="out", help="output directory (default: out)")
    parser.add_argument("--dialect", default="snowflake", choices=["snowflake", "oracle", "generic"])
    parser.add_argument("--target", default="sql", choices=["sql", "snowpark"],
                        help="output format: SQL (default, --dialect applies) or a Snowpark Python "
                             "script (proof-of-concept, Input/Select/Filter/Formula/Output only)")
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
        except Exception as exc:  # noqa: BLE001 - report and keep going across a batch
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
