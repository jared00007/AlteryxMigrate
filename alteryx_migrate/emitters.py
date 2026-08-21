"""Turn each Alteryx tool into one or more SQL CTEs.

Each emitter receives the tool, its resolved upstream CTE names, and a context
object, and returns a list of (cte_name, sql_body) pairs plus any warnings.
Unrecognised tools become pass-through CTEs with a TODO marker so the generated
SQL still runs end to end and the gaps are obvious.
"""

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
    # cte_name -> known output column list, when derivable — either read
    # from Alteryx's own cached MetaInfo (authoritative) or computed by an
    # emitter that has enough information (e.g. Select's own explicit field
    # list). Absence means "unknown", not "empty" — always check with .get().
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
    Range"`` isn't."""
    if not name or not _BARE_IDENT_RE.match(name):
        return '"' + name.replace('"', '""') + '"'
    return name


def _propagate_schema(ctx: EmitContext, src: str, dest: str) -> None:
    """For emitters that don't change the column set (Sort, Sample, a
    Filter branch, ...): carry the known schema forward so downstream
    tools (e.g. a Formula right after a Filter) still benefit from it."""
    schema = ctx.schema_for(src)
    if schema is not None:
        ctx.known_schema[dest] = schema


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
    """Generalises _attr_flag to any attribute name/value, not just booleans
    (e.g. ``<RegExExpression value="..."/>``, ``<Replace expression="..."/>``)."""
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


# ----------------------------------------------------------------------
# individual emitters
# ----------------------------------------------------------------------
FILE_EXT_RE = re.compile(
    r"\.(csv|txt|tsv|xlsx?|xlsm|yxdb|json|xml|parquet|avro|mdb|accdb|sas7bdat|dbf|zip|gz)$",
    re.I,
)
TABLE_RE = re.compile(r"[A-Za-z_][\w$]*(\.[A-Za-z_][\w$]*){0,3}$")


def _classify_source(raw: str) -> tuple[str, str]:
    """Return (kind, value) where kind is 'query', 'table', or 'file'.

    Alteryx stores DB inputs as ``connection_string|||SELECT ...`` and file
    inputs as a path. A dotted three-part table name has a 'suffix' as far as
    pathlib is concerned, so extension matching has to come first.
    """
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
        # Alteryx workflows carry Windows paths; PurePath on Linux won't split
        # on backslashes, so do it explicitly.
        basename = re.split(r"[\\/]", value)[-1]
        table = _slug(basename.rsplit(".", 1)[0]).upper()
        ctx.sources.append(f"{value}  ->  needs landing table (suggested: RAW.{table})")
        ctx.flag(
            tool,
            "review",
            f"File input '{value}' has no warehouse equivalent. Land it as a table "
            f"(suggested RAW.{table}) or point at the system of record.",
        )
        body = f"    -- SOURCE FILE: {value}\n    SELECT * FROM RAW.{table}"
    return [(cte_name(tool), body)]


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
    ctx.known_schema[name] = col_names
    body = f"    SELECT * FROM (VALUES\n        " + ",\n        ".join(rows) + f"\n    ) AS v({cols})"
    return [(name, body)]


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
        # _quote_alias here isn't about aliasing — a source field name that's
        # a bare numeral (real example: AoC-style workflows literally
        # naming columns "1", "2") is a valid Alteryx field name but an
        # unquoted numeral in SQL is a literal, not a column reference.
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
        ctx.flag(
            tool,
            "review",
            "Select keeps unknown/dynamic fields (*Unknown). SQL cannot express "
            "'everything else'; explicit column list emitted instead.",
        )
    if dropped:
        ctx.flag(tool, "info", f"Dropped {len(dropped)} field(s): {', '.join(dropped[:8])}"
                 + (" ..." if len(dropped) > 8 else ""))

    if not has_wildcard_keep:
        # Select's own config fully determines its output columns —
        # reliable regardless of whether the upstream schema is known.
        ctx.known_schema[cte] = output_names

    cols = ",\n        ".join(projections)
    return [(cte, f"    SELECT\n        {cols}\n    FROM {src}")]


_LEADING_ZERO_NUMERAL_RE = re.compile(r"^0\d+$")


def _quote_ambiguous_operand(operand: str) -> str:
    """Alteryx's Simple-Filter Operand is written as a bare token regardless
    of the field's real type. A leading-zero numeral (e.g. "095", a
    zero-padded FIPS/zip code) can never be a genuine number — treating it
    as one is a silent type mismatch in SQL (int literal vs. a string
    column) and a hard SyntaxError in Python/Snowpark ("095" isn't valid
    Python). Quote that specific case as a string; leave every other
    operand exactly as Alteryx wrote it, since we don't know the real type
    otherwise and guessing wrong is worse than leaving it alone."""
    if _LEADING_ZERO_NUMERAL_RE.match(operand.strip()):
        return f'"{operand}"'
    return operand


# Alteryx's Simple-Filter mode has unary operators — IsNull/IsNotNull take
# no right-hand operand at all (confirmed against a real downloaded
# workflow: <Operator>IsNotNull</Operator> with an empty <Operand/>).
# Building a binary comparison unconditionally (the original approach)
# produced "[Field] IsNotNull" — not valid Alteryx expression syntax, so it
# passed through completely untranslated instead of erroring loudly.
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
        # Real schema: Field/Operator/Operand are nested under <Simple>
        # (Operand itself one level deeper, under <Simple><Operands>), not
        # flat under <Configuration> — confirmed against a real downloaded
        # workflow whose Simple-mode Filter otherwise silently produced an
        # empty field name and operand.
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
    # Filtering rows doesn't change the column set.
    _propagate_schema(ctx, src, true_name)
    _propagate_schema(ctx, src, false_name)
    return [
        (true_name, true_body),
        (false_name, false_body),
    ]


def emit_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    fields = list(config.iterfind(".//FormulaField")) if config is not None else []
    if not fields:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    # Alteryx evaluates formula fields top to bottom and a later field can
    # reference an earlier one, so each gets its own layer.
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
            ctx.flag(
                tool,
                "review",
                f"'{target}' is emitted as 'SELECT *, ... AS {target}'. Field types aren't "
                f"tracked, so if {target} already exists upstream (a Formula overwriting an "
                "existing field, a common Alteryx pattern), this produces a duplicate column "
                "and the SQL will fail to run. Add an explicit EXCLUDE or column list once the "
                "upstream schema is confirmed.",
            )
        else:
            ctx.known_schema[name] = new_schema
        ctes.append((name, body))
        current = name
    return ctes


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
        ctx.flag(
            tool,
            "review",
            f"'{target}': OtherRows is set to '{other_rows}', not the default 'Empty'. "
            "LAG/LEAD's NULL-when-missing default doesn't reproduce this; add a third "
            "argument to LAG/LEAD with the intended fill value.",
        )
    name = cte_name(tool)
    body, new_schema = _add_or_overwrite_column(ctx, src, target, result.sql)
    if new_schema is not None:
        ctx.known_schema[name] = new_schema
    elif is_update:
        ctx.flag(
            tool,
            "review",
            f"'{target}' overwrites an existing field via 'SELECT *, ... AS {target}'; "
            "this produces a duplicate column and the SQL will fail to run. Add an "
            "explicit EXCLUDE or column list once the upstream schema is confirmed.",
        )
    return [(name, body)]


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
        ctx.flag(
            tool,
            "review",
            "MultiFieldFormula includes *Unknown dynamic fields; SQL cannot express "
            "'everything else', so only the explicitly listed fields were translated.",
        )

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
        # evaluating; doing the same substitution on the raw expression text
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
            ctx.flag(
                tool,
                "review",
                f"'{target}' overwrites an existing field via 'SELECT *, ... AS {target}'; "
                "this produces a duplicate column and the SQL will fail to run. Add an "
                "explicit EXCLUDE or column list once the upstream schema is confirmed.",
            )
        ctes.append((name, body))
        current = name
    return ctes


def emit_generate_rows(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    if config is None:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) \
        or "GeneratedValue"
    quoted_target = _quote_alias(target)

    # Alteryx's Expression_Cond/Expression_Loop reference the loop variable
    # as a BARE word matching the target field's own name (unlike every
    # other field reference, which uses [Brackets]). Wrapping it in brackets
    # first routes it through the same field-quoting logic as everything
    # else, so a target name needing quoting (spaces, punctuation) stays
    # consistent between the alias definition and the expressions that use it.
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
    ctx.flag(
        tool,
        "review",
        f"'{target}' is emitted as a recursive CTE (Generate Rows -> a SQL WHILE loop). "
        "Most engines cap recursion depth (Snowflake defaults to 100 levels) — raise it "
        "if a source row needs to generate more rows than that.",
    )

    name = cte_name(tool)
    if ctx.translator.dialect == "snowflake":
        recursive_select = (
            f"SELECT {name}.* EXCLUDE ({quoted_target}), ({loop_result.sql}) AS {quoted_target}\n"
            f"            FROM {name}"
        )
    else:
        if ctx.translator.dialect == "oracle":
            ctx.flag(
                tool,
                "review",
                f"'{target}': Oracle has no SELECT * EXCLUDE; the recursive step keeps "
                "the prior iteration's column alongside the newly computed one, a "
                "duplicate column that will fail to run. Add an explicit column list "
                "once the upstream schema is confirmed.",
            )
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
        # No usable key on one (or both) sides: there's no column to build a
        # real ON clause or an anti-join NULL-check from, so don't guess at
        # one (that previously fell back to a literal "1" as a column name,
        # which isn't valid SQL). Emit only a flagged cross-join placeholder.
        ctx.flag(
            tool,
            "blocker",
            "Join has no key fields on one or both sides (join by record position?). "
            "Emitted as a cross-join placeholder — write the join condition by hand.",
        )
        join_body = (
            f"    -- TODO: no join key fields found; replace with the real join condition\n"
            f"    SELECT l.*, r.*\n    FROM {left} l\n    CROSS JOIN {right} r"
        )
        return [(cte_name(tool, "Join"), join_body)]

    if len(left_fields) != len(right_fields):
        ctx.flag(
            tool,
            "review",
            f"Join has {len(left_fields)} left key field(s) but {len(right_fields)} right "
            "key field(s); only the first matching pairs are used in the ON clause below. "
            "Verify the join condition manually.",
        )
    on_clause = " AND ".join(f"l.{_quote_alias(lf)} = r.{_quote_alias(rf)}" for lf, rf in zip(left_fields, right_fields))

    left_schema = ctx.schema_for(left)
    right_schema = ctx.schema_for(right)
    join_name = cte_name(tool, "Join")
    if left_schema is not None and right_schema is not None:
        # Both sides known: reproduce Alteryx's real behavior — a right-side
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
        ctx.flag(
            tool,
            "review",
            "Alteryx J output renames duplicate right-side columns with a 'Right_' "
            "prefix. 'l.*, r.*' will collide on shared names — set an explicit "
            "column list before running (upstream schema wasn't known, so this "
            "couldn't be resolved automatically).",
        )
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


def emit_summarize(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    group_by: list[str] = []
    aggregates: list[str] = []
    output_names: list[str] = []

    for sf in (config.iterfind(".//SummarizeField") if config is not None else []):
        field_name = sf.get("field", "")
        qfield = _quote_alias(field_name)  # reference position — see note on emit_select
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
            ctx.flag(
                tool,
                "review",
                f"'{action}' on {field_name} depends on row order; MIN/MAX substituted. "
                "Use FIRST_VALUE with an explicit ORDER BY if order matters.",
            )
        if action == "concat" and ctx.translator.dialect == "oracle":
            # Oracle's LISTAGG requires WITHIN GROUP (ORDER BY ...); Snowflake's
            # doesn't. Order isn't tracked here, so pick a stable, arbitrary
            # ORDER BY and flag it for review.
            ctx.flag(
                tool,
                "review",
                f"Oracle LISTAGG on {field_name} needs an explicit WITHIN GROUP ORDER BY; "
                f"'{field_name}' was used as a stable placeholder. Confirm the intended order.",
            )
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
    # Summarize's own config fully determines its output columns.
    ctx.known_schema[name] = output_names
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
    ctx.flag(
        tool,
        "info",
        "Sort order is not guaranteed to survive downstream CTEs. Keep the "
        "ORDER BY on the final SELECT instead if it matters.",
    )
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
    numbered = (
        f"    SELECT *, ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY 1) AS _rn\n    FROM {src}"
    )
    helper = f"{cte_name(tool)}_ranked"
    schema = ctx.schema_for(src)
    unique_name = cte_name(tool, "Unique")
    duplicate_name = cte_name(tool, "Duplicate")
    if schema is not None:
        # Known schema: an explicit column list drops the _rn helper on any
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
        # EXCLUDE is Snowflake/DuckDB-only. Without a known column list we
        # can't build an explicit SELECT, so leave _rn in place rather than
        # emit invalid SQL — flagged below so it isn't silent.
        ctx.flag(
            tool,
            "review",
            f"'{ctx.translator.dialect}' has no SELECT * EXCLUDE equivalent; the helper "
            "column '_rn' is left in the Unique/Duplicate output. Drop it with an "
            "explicit column list once the schema is known.",
        )
        unique_select = f"    SELECT * FROM {helper} WHERE _rn = 1"
        duplicate_select = f"    SELECT * FROM {helper} WHERE _rn > 1"
    return [
        (helper, numbered),
        (unique_name, unique_select),
        (duplicate_name, duplicate_select),
    ]


def emit_append_fields(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    # Anchors are literally "Targets" and "Source" in the XML (not "Target").
    target = upstream.get("Targets") or upstream.get("Target")
    source = upstream.get("Source")
    if not target or not source:
        ctx.flag(tool, "blocker", "Append Fields is missing a Target or Source input.")
        return [(cte_name(tool), f"    SELECT * FROM {target or source or 'MISSING_INPUT'}")]

    ctx.flag(
        tool,
        "review",
        "Append Fields is a full cross join (cartesian product) of Target x Source. "
        "'t.*, s.*' will collide on any shared column names — set an explicit column "
        "list before running.",
    )
    body = f"    SELECT t.*, s.*\n    FROM {target} t\n    CROSS JOIN {source} s"
    return [(cte_name(tool), body)]


def _sql_string_literal(text: str) -> str:
    """Plain SQL string literal — just '' quote-doubling, no dialect-specific
    backslash handling (that's _regex_literal's concern, for regex patterns)."""
    return "'" + text.replace("'", "''") + "'"


def _regex_literal(text: str, dialect: str) -> str:
    # Snowflake single-quoted literals process C-style backslash escapes by
    # default, so a literal backslash (ubiquitous in regex patterns, e.g.
    # \d, \1 backreferences) must be doubled to survive. Oracle's literals
    # do NOT interpret backslash at all — doubling there would insert two
    # literal backslashes and silently break the pattern (a backreference
    # like \1 becomes an escaped backslash followed by a literal "1").
    escaped = text.replace("\\", "\\\\") if dialect == "snowflake" else text
    return "'" + escaped.replace("'", "''") + "'"


def _regex_char_class(chars: str) -> str:
    """Escape literal characters for safe use inside a `[...]` regex
    character class. Alteryx's Text To Columns Delimiters field is a SET of
    individual delimiter characters -- any one of them splits, not the
    literal multi-character string -- matching strtok()/STRTOK semantics,
    not a literal-substring split."""
    return re.sub(r"([\\\]^-])", r"\\\1", chars)


def emit_text_to_columns(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Verified against a real downloaded workflow's 'Split to Columns'
    config (Field/ErrorHandling/RootName/Delimeters/NumFields). 'Split to
    Rows' mode has a different, unverified XML shape and is flagged rather
    than guessed."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    name = cte_name(tool)
    if config is None:
        return [(name, f"    SELECT * FROM {src}")]

    field = _text(config, "Field")
    root_name = _text(config, "RootName") or "Col"
    delims = _attr(config, "Delimeters") or ","
    num_fields_raw = _attr(config, "NumFields")
    num_fields = int(num_fields_raw) if num_fields_raw.isdigit() else 0
    error_handling = _text(config, "ErrorHandling", "Last")

    if not field or num_fields < 1:
        ctx.flag(
            tool, "blocker",
            "Text To Columns has no Field/NumFields configured, or is in 'Split to Rows' "
            "mode (only 'Split to Columns' mode is translated here -- Split to Rows needs "
            "a table-generating function and its XML shape hasn't been verified against a "
            "real file). Passed the row through unchanged.",
        )
        return [(name, f"    SELECT * FROM {src}")]

    if error_handling.lower() != "last":
        ctx.flag(
            tool, "review",
            f"Text To Columns' ErrorHandling is '{error_handling}', not the verified "
            "'Last' case -- the last column is emitted as a plain token extraction (same "
            "as every other column) rather than a 'rest of the string' remainder. Verify "
            "this matches the intended behavior.",
        )

    if ctx.schema_for(src) is None:
        ctx.flag(
            tool, "review",
            f"'{root_name}1'..'{root_name}{num_fields}' are emitted as 'SELECT *, ...'. "
            "Upstream schema isn't known, so if any of those names already exist, this "
            "produces a duplicate column and the SQL will fail to run.",
        )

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
        # whole string) when there aren't that many delimiters -- the column
        # simply doesn't exist for that row in Alteryx either. REGEXP_INSTR's
        # option=1 (position-after-match) is shared syntax on both dialects.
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


# Alteryx's DateTime TOOL format tokens (dd, Mon, yy, ...) -- a different,
# letter-based vocabulary from the formula language's %-style
# DateTimeFormat/DateTimeParse function tokens (see expressions.py). Verified
# against a real downloaded workflow ('dd-Mon-yy'). Case is load-bearing, not
# decorative: lowercase 'mm' is minutes, uppercase 'MM' is month -- mapped
# explicitly rather than guessed, longest token first so 'MM' isn't matched
# inside 'Month'/'Mon' and a lone 'm' doesn't misfire inside 'mm'.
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
    String (TO_CHAR). Verified against a real downloaded workflow."""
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
            ctx.flag(
                tool, "review",
                f"'{target}': Oracle REGEXP_LIKE is a boolean condition (pre-23c) — valid in "
                "WHERE/CASE WHEN but not as a plain SELECT column value. Verify the context.",
            )
        else:
            flags = ", 'i'" if case_insensitive else ""
            expr = f"RLIKE({_quote_alias(field)}, {pattern_literal}{flags})"
        body = f"    SELECT\n        *,\n        {expr} AS {_quote_alias(target)}\n    FROM {src}"
        return [(cte_name(tool), body)]

    if method == "Replace":
        replacement = _regex_literal(_attr(config, "Replace", attr="expression"), dialect)
        expr = f"REGEXP_REPLACE({_quote_alias(field)}, {pattern_literal}, {replacement})"
        if case_insensitive:
            ctx.flag(
                tool, "review",
                f"RegEx Replace on '{field}' is case-insensitive in Alteryx; verify "
                "REGEXP_REPLACE's default case sensitivity and add a match-parameter "
                "argument if it doesn't already match.",
            )
        # Replaces the SAME field in place — a duplicate-column risk against
        # SELECT * unless the schema is known (explicit list) or the
        # dialect has EXCLUDE (Snowflake only).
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
                ctx.flag(
                    tool, "review",
                    f"'{field}': Oracle has no SELECT * EXCLUDE; the replaced value collides "
                    "with the original column, a duplicate column that will fail to run. Add "
                    "an explicit column list once the upstream schema is confirmed.",
                )
            body = f"    SELECT\n        *,\n        {expr} AS {_quote_alias(field)}\n    FROM {src}"
        return [(name, body)]

    # ParseComplex (user-named output fields) / ParseSimple (generic
    # RegExOut1..N) both extract capture groups the same way; only the
    # target field names differ.
    if method == "ParseSimple" and _attr_flag(config, "ParseSimple/SplitToRows"):
        ctx.flag(
            tool, "blocker",
            "RegEx Parse with 'split to rows' needs a table-generating function (one row "
            "per match), structurally different from the other RegEx modes here — write "
            "by hand.",
        )
        return [(cte_name(tool), f"    -- TODO: RegEx split-to-rows not translated\n    SELECT * FROM {src}")]

    if method == "ParseSimple":
        num_fields = int(_attr(config, "ParseSimple/NumFields", default="1") or "1")
        group_names = [f"RegExOut{i}" for i in range(1, num_fields + 1)]
    else:
        group_names = [f.get("field", f"RegExOut{i}") for i, f in enumerate(config.iterfind("ParseComplex/Field"), start=1)]

    if not group_names:
        return [(cte_name(tool), f"    SELECT * FROM {src}")]

    ctx.flag(
        tool, "review",
        "RegEx group-extraction syntax (the 'e' extract flag / subexpr argument position) "
        "is version-sensitive on some engines — verify against your actual Snowflake/Oracle "
        "version.",
    )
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
        ctx.flag(
            tool, "review",
            "Transpose includes *Unknown dynamic fields; SQL cannot express 'everything "
            "else', so only the explicitly selected data fields were unpivoted.",
        )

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
    # already-resolved header values (Properties/MetaInfo/RecordInfo, each
    # Field's source attribute encoding the header value it resolved to).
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
            ctx.flag(
                tool, "info",
                "CrossTab pivot columns were resolved from Alteryx's cached output schema "
                "(the last-known distinct header values). Re-verify if the source data's "
                "distinct values may have changed since the workflow was last run.",
            )
            body = "    SELECT\n        " + ",\n        ".join(projections) + f"\n    FROM {src}"
            if group_cols:
                body += f"\n    GROUP BY {', '.join(group_cols)}"
            ctx.known_schema[name] = group_fields + resolved_names
            return [(name, body)]

    ctx.flag(
        tool, "blocker",
        "CrossTab pivots on the distinct values of a data column, which can't be known "
        "from the workflow's structure alone, and no cached output schema was found in "
        "this file to resolve them from. Provide the pivot columns by hand, or re-run "
        "the workflow in Designer (with a live connection) and re-export so Alteryx "
        "caches the resolved column list.",
    )
    return [(name, f"    -- TODO: CrossTab needs known pivot values (see report)\n    SELECT * FROM {src}")]


def emit_dynamic_rename(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    name = cte_name(tool)
    old_schema = ctx.schema_for(src)
    new_schema = tool.cached_output_schema
    # Dynamic Rename's actual old->new mapping comes from a second input
    # stream of data (or a formula) at runtime — not resolvable from config.
    # If both the upstream schema and Alteryx's cached post-rename schema
    # are known and the same length, pair them up positionally.
    if old_schema is not None and new_schema is not None and len(old_schema) == len(new_schema):
        projections = [
            _quote_alias(old) if old == new else f"{_quote_alias(old)} AS {_quote_alias(new)}"
            for old, new in zip(old_schema, new_schema)
        ]
        ctx.flag(
            tool, "info",
            "Dynamic Rename's column mapping was resolved from Alteryx's cached output "
            "schema (the last-known name mapping), paired positionally with the upstream "
            "schema. Re-verify if the mapping source data has changed since.",
        )
        ctx.known_schema[name] = new_schema
        return [(name, "    SELECT\n        " + ",\n        ".join(projections) + f"\n    FROM {src}")]

    ctx.flag(
        tool, "blocker",
        "Dynamic Rename resolves its old->new column mapping from data at runtime (a "
        "second input stream or a formula), which can't be known from the workflow's "
        "structure alone. No cached output schema (or no known upstream schema) was "
        "available to resolve it from — provide the rename mapping by hand.",
    )
    return [(name, f"    -- TODO: Dynamic Rename mapping not resolved\n    SELECT * FROM {src}")]


def emit_dynamic_select(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "Formula") if config is not None else "Formula"
    ctx.flag(
        tool, "blocker",
        f"Dynamic Select mode '{mode}' isn't translated — 'FieldTypes' mode needs "
        "field-type tracking (not implemented) and 'Formula' mode evaluates a "
        "per-field-name predicate that would need a small expression evaluator (not "
        "implemented). Write the equivalent explicit column list by hand.",
    )
    return [(cte_name(tool), f"    -- TODO: Dynamic Select ({mode}) not translated\n    SELECT * FROM {src}")]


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

    ctx.flag(
        tool, "review",
        "Running Total is emitted as SUM() OVER(...) with a placeholder ORDER BY 1; "
        "Alteryx used physical stream order (usually the upstream Sort) — replace with "
        "the real ordering column(s).",
    )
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
        # Running-total fields overwrite in place (same name), so the
        # output schema is unchanged from the input.
        ctx.known_schema[name] = list(schema)
    else:
        ctx.flag(
            tool, "review",
            "Each running-total field is also overwritten in place via 'SELECT *, ... "
            "AS same-name', a duplicate-column risk once the schema is known.",
        )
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
        # and no clean single-window-function equivalent — flag rather than
        # guess at an unverified config shape.
        ctx.flag(
            tool, "blocker",
            f"Tile method '{method}' isn't translated (only EqualRecords -> NTILE is "
            "mapped here); write by hand.",
        )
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
        # sampling need different SQL (ORDER BY + LIMIT, OFFSET, modulo on
        # ROW_NUMBER, TABLESAMPLE, ...) that LIMIT alone can't reproduce.
        ctx.flag(
            tool,
            "review",
            f"Sample mode '{mode}' is not 'First N'; 'LIMIT {n}' does not reproduce "
            "Alteryx's Last/Skip/1-of-every-N/percentage sampling. Rewrite by hand.",
        )
        return [(name, f"    -- TODO: Sample mode '{mode}' not translated (only "
                 f"'First N' is supported)\n    SELECT * FROM {src}\n    LIMIT {n}")]
    return [(name, f"    SELECT * FROM {src}\n    LIMIT {n}")]


def output_destination(tool: Tool) -> str:
    """The single source of truth for an Output tool's write target, so the
    report (ctx.targets) and the generated CREATE TABLE statement never
    disagree about where a workflow writes."""
    return _text(tool.config, "File") or tool.annotation or "TARGET_TABLE"


def emit_output(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    ctx.targets.append(output_destination(tool))
    return [(cte_name(tool), f"    SELECT * FROM {src}")]


def emit_passthrough(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = _only(upstream) or "MISSING_INPUT"
    detail = f" (macro: {tool.macro})" if tool.macro else ""
    ctx.flag(
        tool,
        "blocker",
        f"No emitter for '{tool.kind}'{detail}. Emitted as pass-through — logic here "
        "must be written by hand.",
    )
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
    "Input": emit_input,
    "TextInput": emit_text_input,
    "Select": emit_select,
    "Filter": emit_filter,
    "Formula": emit_formula,
    "MultiRowFormula": emit_multi_row_formula,
    "MultiFieldFormula": emit_multi_field_formula,
    "GenerateRows": emit_generate_rows,
    "Join": emit_join,
    "AppendFields": emit_append_fields,
    "TextToColumns": emit_text_to_columns,
    "DateTime": emit_datetime,
    "RegEx": emit_regex,
    "RunningTotal": emit_running_total,
    "Transpose": emit_transpose,
    "CrossTab": emit_cross_tab,
    "DynamicRename": emit_dynamic_rename,
    "DynamicSelect": emit_dynamic_select,
    "Rank": emit_rank,
    "Tile": emit_tile,
    "Summarize": emit_summarize,
    "Sort": emit_sort,
    "Unique": emit_unique,
    "Union": emit_union,
    "Sample": emit_sample,
    "Output": emit_output,
}

SUPPORTED_KINDS = sorted(EMITTERS)
