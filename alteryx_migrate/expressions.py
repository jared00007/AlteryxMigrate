"""Translate Alteryx formula-language expressions into SQL.

Alteryx's expression language looks like SQL but differs in ways that silently
produce wrong results if you translate naively:

  * ``||`` is logical OR, not string concatenation
  * ``+`` concatenates strings as well as adding numbers
  * string literals use double quotes
  * ``Substring`` is 0-indexed; SQL's ``SUBSTR`` is 1-indexed
  * ``DateTimeDiff(a, b, unit)`` has its arguments in the opposite order
    from ``DATEDIFF(unit, start, end)``

Every one of those is a place a hand-migration introduces a bug.
"""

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

    def __str__(self) -> str:  # pragma: no cover - convenience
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

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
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
        survives untouched.
        """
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
            # logic
            "iif": iif,
            "isnull": lambda a: f"({a[0]} IS NULL)",
            "isempty": lambda a: f"(COALESCE({a[0]}, '') = '')",
            "null": lambda a: "NULL",
            "coalesce": simple("COALESCE"),
            # strings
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
            # numbers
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
            # conversion
            "todate": simple("TO_DATE"),
            "todatetime": simple("TO_TIMESTAMP"),
            # dates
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

    Padding inside a literal ('A  B') is data, so it must survive.
    """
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
