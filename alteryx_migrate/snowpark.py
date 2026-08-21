"""Proof-of-concept second output target: Snowpark Python instead of SQL.

Scope is deliberately narrow — Input, Select, Filter, Formula, Output — to
prove the pattern (a real DataFrame-per-tool script, not a wrapper around the
SQL we already generate) before committing to full tool coverage. Snowpark
pushes down to the same Snowflake SQL engine the ``snowflake`` SQL dialect
targets, so many function names mirror expressions.py's Snowflake mapping.
The real differences are the render shape (``F.func(...)`` / ``col("x")``
instead of bare SQL) and operator-overloading traps that are Snowpark-
specific, not SQL ones: Python's ``and``/``or``/``not`` silently don't work
on Snowpark ``Column`` objects, and ``&``/``|`` bind *tighter* than
comparisons in Python — ``a > 1 | b > 2`` parses as ``a > (1 | b) > 2``
without explicit parens. That trap is handled structurally below (recursive
split-and-wrap), not by a naive text substitution, because it's exactly the
"runs cleanly, returns wrong answers" category this whole tool exists to
catch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from .emitters import (
    EmitContext,
    Issue,
    _attr,
    _attr_flag,
    _build_simple_filter_expression,
    _classify_source,
    _CROSSTAB_HEADER_SOURCE_RE,
    _propagate_schema,
    _quote_alias,
    _regex_char_class,
    _slug,
    _text,
    _translate_datetime_tool_format,
    output_destination,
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
    """``text[start]`` is an opening ``'``; return the index just past the
    matching close, honouring backslash-escapes (Python string rules, not
    SQL's doubled-quote rule)."""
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

    def __str__(self) -> str:  # pragma: no cover
        return self.code


class SnowparkExpressionTranslator:
    def __init__(self):
        self.warnings: list[str] = []
        self.functions = self._build_function_map()
        self._multi_row: dict[str, str | None] | None = None
        self._multi_row_placeholders: dict[str, str] = {}

    def translate(
        self, expression: str, multi_row: dict[str, str | None] | None = None
    ) -> SnowparkResult:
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
        (IF/THEN/ELSEIF/ELSE/ENDIF's branches need full re-translation from
        raw Alteryx text, not just a continuation of the linear pipeline —
        each branch can itself contain fields, literals, nested IFs, etc.)."""
        if_code = self._try_rewrite_if_expression(raw)
        if if_code is not None:
            return if_code
        # Alteryx's "X IN (a, b, c)" needs real restructuring for Snowpark
        # (Column.isin(...) is a method call on X, not an operator) — SQL's
        # IN(...) is left-as-is because "X IN (a,b,c)" already happens to be
        # valid SQL, but Python has nothing shaped like that. Rewritten to a
        # synthetic call BEFORE literal/field normalisation, so the value
        # (still raw [Field]/"literal" syntax here) still flows through the
        # normal passes once inside the synthetic call's parens.
        raw = self._IN_OPERATOR_RE.sub(lambda m: f"__ISIN__({m.group(1)}, ", raw)
        text = self._normalise_literals(raw)
        text = self._normalise_fields(text)
        text = self._normalise_keywords(text)
        # A user-added outer paren around a whole condition (very common:
        # "IF ([A] > 1 && [B] > 2) THEN ...") puts its && at paren-depth 1,
        # not 0 — invisible to _wrap_boolean_ops's top-level scan, which
        # would otherwise leave it as raw "&&" (a SyntaxError). Stripping
        # fully-redundant outer parens first exposes it as top-level again.
        text = self._strip_redundant_outer_parens(text)
        text = self._wrap_boolean_ops(text)
        text = self._normalise_operators(text)
        text = self._rewrite_calls(text)
        return _collapse_whitespace(text)

    _IF_TOKEN_RE = re.compile(r"\b(IF|THEN|ELSEIF|ELSE|ENDIF)\b", re.I)

    # Captures the value immediately before "IN (" — a [Field] reference or
    # a "literal" — so it can be turned into a synthetic __ISIN__(value, ...)
    # call. Only these two shapes are handled; a more complex left-hand
    # expression (e.g. a function call result) falls through unmatched and
    # keeps the old "Unmapped function" warning behavior rather than a
    # silent wrong rewrite.
    _IN_OPERATOR_RE = re.compile(r'(\[[^\]]+\]|"(?:[^"\\]|\\.)*")\s+IN\s*\(', re.I)

    def _try_rewrite_if_expression(self, raw: str) -> str | None:
        """``IF a THEN b ELSEIF c THEN d ELSE e ENDIF`` -> ``F.when(a, b)
        .when(c, d).otherwise(e)``. Alteryx also accepts this keyword form
        alongside IIF() — arguably more common in real workflows — and
        unlike IIF (a single function call with 3 args split by the normal
        comma-splitter), this needs real segment parsing: finding the
        top-level THEN/ELSEIF/ELSE/ENDIF boundaries while tracking quote,
        paren, AND nested-IF depth (a branch can itself contain a nested IF
        block, whose own THEN/ELSE/ENDIF must not be mistaken for the outer
        one's)."""
        text = raw.strip()
        if not re.match(r"(?i)^IF\b", text):
            return None

        positions: list[tuple[str, int, int]] = []
        depth = 0
        if_depth = 1  # already "inside" the leading IF
        i = 2  # length of "IF"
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
                        # A nested IF's own THEN/ELSEIF/ELSE never belong to
                        # the outer block, checked via if_depth==1 below —
                        # but that check must never fire for the nested IF
                        # token itself, so bump depth first.
                        if_depth += 1
                    elif kw == "ENDIF":
                        # Whether this ENDIF is OURS depends on the depth
                        # *before* closing it: depth 1 means we're about to
                        # close the outer block (record it, we're done);
                        # depth 2+ means it closes a nested block instead —
                        # checking depth after decrementing (old code) can't
                        # tell those apart, since both land back at depth 1.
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
        """Alteryx accepts both symbol (``&&``) and word (``AND``) forms of
        its boolean operators. Word forms get folded into the symbol forms
        here (quote-aware, so string data containing "and"/"or" as text
        isn't corrupted) so _wrap_boolean_ops only has one shape to handle."""
        def repl(m: re.Match) -> str:
            return self._KEYWORD_SUB[m.group().upper()]

        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            j = i
            while j < len(text) and text[j] != "'":
                j += 1
            out.append(self._KEYWORD_RE.sub(repl, text[i:j]))
            i = j
        return "".join(out)

    @staticmethod
    def _strip_redundant_outer_parens(text: str) -> str:
        """Repeatedly strip a `(...)` wrapping the ENTIRE text (not just its
        start), e.g. "(a > 1 && b > 2)" -> "a > 1 && b > 2". Leaves
        "(a) + (b)" alone — its first paren closes at index 2, not at the
        end, so it isn't a single redundant wrap."""
        t = text.strip()
        while t.startswith("(") and t.endswith(")"):
            depth = 0
            i = 0
            n = len(t)
            closed_early = False
            while i < n:
                ch = t[i]
                if ch == "'":
                    i = _py_string_literal_end(t, i)
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i != n - 1:
                        closed_early = True
                        break
                i += 1
            if closed_early or depth != 0:
                break
            t = t[1:-1].strip()
        return t

    # ------------------------------------------------------------------
    # literals: Alteryx "..." -> Python '...'
    # ------------------------------------------------------------------
    def _normalise_literals(self, text: str) -> str:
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
                literal = "".join(buf).replace("\\", "\\\\").replace("'", "\\'")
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

    # ------------------------------------------------------------------
    # fields: [Field] -> col('Field')
    # ------------------------------------------------------------------
    def _normalise_fields(self, text: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] == "'":
                end = _py_string_literal_end(text, i)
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
        if inner.startswith("_Current") or inner.startswith("_"):
            self.warnings.append(f"Special field '[{inner}]' left as-is for review.")
        escaped = inner.replace("\\", "\\\\").replace("'", "\\'")
        return f"col('{escaped}')"

    def _multi_row_field_ref(self, inner: str) -> str:
        """``[Row-1:Field]``/``[Row+2:Field]`` -> F.lag/F.lead, when a
        MultiRowFormula emitter has supplied Window context via
        translate(multi_row=...). Mirrors expressions.py's SQL version,
        including WHY a placeholder is needed: injecting the real
        "F.lag(...).over(...)" text here (this runs inside
        _normalise_fields, early in the pipeline) would have it re-scanned
        by _rewrite_calls later, which would mistake the bare "lag(" for an
        unmapped Alteryx function and mangle it — the same class of bug
        already hit twice in this file (col() and the IF/IN rewrites)."""
        row_part, _, field = inner.partition(":")
        match = self._ROW_OFFSET_RE.match(row_part.strip())
        if not match or self._multi_row is None:
            self.warnings.append(
                f"Multi-row reference '[{inner}]' has no Snowpark equivalent outside a "
                "MultiRowFormula context; needs a Window spec (F.lag/F.lead) written by hand."
            )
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
                "whatever the upstream Sort produced) — replace with the real ordering column(s)."
            )
        window = f"Window{f'.partition_by({partition})' if partition else ''}.order_by({order_by})"
        resolved = f"{fn}({field_code}, {abs(offset)}).over({window})"

        placeholder = f"__MULTIROW_{len(self._multi_row_placeholders)}__"
        self._multi_row_placeholders[placeholder] = resolved
        return placeholder

    # ------------------------------------------------------------------
    # the precedence-critical pass: || / && must become parenthesised
    # `|` / `&`, recursively, or Python silently mis-groups them against
    # whatever comparison sits on either side.
    # ------------------------------------------------------------------
    def _wrap_boolean_ops(self, text: str) -> str:
        for token, py_op in (("||", "|"), ("&&", "&")):
            segments = self._split_top_level(text, token)
            if segments is not None:
                return f" {py_op} ".join(f"({self._wrap_boolean_ops(s.strip())})" for s in segments)
        return text

    @staticmethod
    def _split_top_level(text: str, token: str) -> list[str] | None:
        """Split on every top-level occurrence of ``token`` (outside quotes
        and parens/brackets). Returns None if it never occurs at depth 0."""
        parts: list[str] = []
        depth = 0
        i = 0
        start = 0
        found = False
        while i < len(text):
            ch = text[i]
            if ch == "'":
                i = _py_string_literal_end(text, i)
                continue
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif depth == 0 and text.startswith(token, i):
                parts.append(text[start:i])
                i += len(token)
                start = i
                found = True
                continue
            i += 1
        if not found:
            return None
        parts.append(text[start:])
        return parts

    # ------------------------------------------------------------------
    # remaining operators
    # ------------------------------------------------------------------
    def _normalise_operators(self, text: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            # Compound comparison operators pass through untouched — check
            # these as whole 2-char tokens BEFORE the bare '=' rule below,
            # or '!=' would get its second char rewritten into '!==' .
            if (
                text.startswith("!=", i)
                or text.startswith("<=", i)
                or text.startswith(">=", i)
                or text.startswith("==", i)
            ):
                out.append(text[i : i + 2])
                i += 2
                continue
            if ch == "=":
                # Alteryx equality is '=' (like SQL); Python's '=' is
                # assignment, not comparison — without this, every equality
                # check becomes a SyntaxError at best, or silently means
                # something else if it somehow parsed.
                out.append("==")
                i += 1
                continue
            if ch == "!":
                # Prefix NOT on a Snowpark Column is `~`, which (like |/&)
                # binds tighter than comparisons. Emitted as-is with a
                # warning rather than guessing the intended scope, since
                # unlike ||/&& this is a prefix operator with no fixed-width
                # right boundary to safely auto-wrap in a lexical pass.
                self.warnings.append(
                    "Unary '!' emitted as '~'; verify the parenthesisation by hand — "
                    "'~' binds tighter than comparisons in Python, same trap as | and &."
                )
                out.append("~")
                i += 1
                continue
            out.append(ch)
            i += 1
        result = "".join(out)
        if "+" in result:
            self.warnings.append(
                "Expression uses '+'. Alteryx overloads it for string concatenation; "
                "Snowpark's Column '+' is numeric-only — use F.concat(...) if this is "
                "meant to join strings."
            )
        return result

    # ------------------------------------------------------------------
    # function calls
    # ------------------------------------------------------------------
    def _rewrite_calls(self, text: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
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
            self.warnings.append(
                f"Unmapped function '{name}' passed through unchanged; confirm the "
                f"Snowpark equivalent (usually snowflake.snowpark.functions.{name.lower()})."
            )
            return f"F.{name.lower()}({', '.join(args)})"
        try:
            return handler(args)
        except (IndexError, ValueError) as exc:
            self.warnings.append(f"Could not translate '{name}': {exc}")
            return f"F.{name.lower()}({', '.join(args)})"

    @staticmethod
    def _match_paren(text: str, start: int) -> int:
        depth = 0
        i = start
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
        args: list[str] = []
        depth = 0
        current: list[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                end = _py_string_literal_end(text, i)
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
        return args

    # ------------------------------------------------------------------
    # function map — same headline traps as the SQL translator, different
    # render shape. Scoped to what Formula/Filter need for the PoC's 5 tools.
    # ------------------------------------------------------------------
    def _build_function_map(self) -> dict[str, Callable[[list[str]], str]]:
        def simple(fn_name: str) -> Callable[[list[str]], str]:
            return lambda a: f"F.{fn_name}({', '.join(a)})"

        def iif(a: list[str]) -> str:
            if len(a) < 3:
                raise ValueError("IIF expects 3 arguments")
            return f"F.iff({a[0]}, {a[1]}, {a[2]})"

        def substring(a: list[str]) -> str:
            # Alteryx is 0-indexed; Snowpark's F.substring is 1-indexed,
            # same trap as SQL's SUBSTR.
            start = a[1].strip()
            try:
                shifted = str(int(start) + 1)
            except ValueError:
                shifted = f"({start}) + 1"
            if len(a) >= 3:
                return f"F.substring({a[0]}, {shifted}, {a[2]})"
            return f"F.substring({a[0]}, {shifted})"

        def datetime_diff(a: list[str]) -> str:
            # Alteryx: DateTimeDiff(dt1, dt2, unit) == dt1 - dt2.
            # Snowpark: F.datediff(unit, start, end) == end - start. Same
            # reversed-argument trap as the SQL DATEDIFF mapping.
            unit = a[2].strip().strip("'").strip('"')
            return f"F.datediff('{unit}', {a[1]}, {a[0]})"

        def datetime_add(a: list[str]) -> str:
            unit = a[2].strip().strip("'").strip('"')
            return f"F.dateadd('{unit}', F.lit({a[1]}), {a[0]})"

        def isin(a: list[str]) -> str:
            # __ISIN__(value, item1, item2, ...) synthesized by
            # _IN_OPERATOR_RE. A Column (value came from a [Field] ref, so
            # by now it's a `col(...)` call) needs .isin(...) — Python's
            # native `in` doesn't work on Column (its __eq__ returns another
            # Column, not a bool). A plain literal value works fine with
            # native `in`, and a single-item list needs a trailing comma or
            # `("x")` collapses to just "x" (a string), turning membership
            # into an unrelated substring check.
            value, items = a[0], a[1:]
            if value.startswith("col("):
                return f"{value}.isin({', '.join(items)})"
            trailing = "," if len(items) == 1 else ""
            return f"({value} in ({', '.join(items)}{trailing}))"

        return {
            # _normalise_fields already emits finished col('Field') text;
            # registered here so _rewrite_calls's later scan (it re-walks
            # the whole string looking for NAME( patterns) recognises it as
            # already-final Python instead of an unrecognised "Alteryx
            # function" needing an F.col(...) rewrite — the exact same class
            # of bug as the LAG/LEAD-getting-reparsed issue in expressions.py.
            "col": lambda a: f"col({', '.join(a)})",
            "__isin__": isin,
            "iif": iif,
            "isnull": lambda a: f"{a[0]}.is_null()",
            "coalesce": simple("coalesce"),
            "trim": simple("trim"),
            "trimleft": simple("ltrim"),
            "trimright": simple("rtrim"),
            "uppercase": simple("upper"),
            "lowercase": simple("lower"),
            "length": simple("length"),
            "substring": substring,
            "left": lambda a: f"F.substring({a[0]}, 1, {a[1]})",
            "right": lambda a: f"F.substring({a[0]}, -({a[1]}))",
            "contains": lambda a: f"{a[0]}.contains({a[1]})",
            "startswith": lambda a: f"{a[0]}.startswith({a[1]})",
            "endswith": lambda a: f"{a[0]}.endswith({a[1]})",
            "abs": simple("abs"),
            "round": simple("round"),
            "datetimediff": datetime_diff,
            "datetimeadd": datetime_add,
            "datetimetoday": lambda a: "F.current_date()",
            "datetimenow": lambda a: "F.current_timestamp()",
        }


def _collapse_whitespace(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            end = _py_string_literal_end(text, i)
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


# ----------------------------------------------------------------------
# emitters — one DataFrame variable per tool, mirroring emitters.py's one
# CTE per tool. Scoped to SUPPORTED_SNOWPARK_KINDS.
# ----------------------------------------------------------------------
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
    """A Python double-quoted string literal for arbitrary text (field
    names, etc.) — not to be confused with _py_string_literal_end, which
    scans already-built Alteryx-expression output."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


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
        ctx.flag(
            tool,
            "review",
            f"File input '{value}' has no warehouse equivalent. Land it as a table "
            f"(suggested RAW.{table}) or point at the system of record.",
        )
        line = f'{var} = session.table("RAW.{table}")  # SOURCE FILE: {value}'
    return [(var, line)]


def emit_select(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    projections: list[str] = []
    dropped: list[str] = []
    has_wildcard_keep = False

    for sf in (config.iterfind(".//SelectField") if config is not None else []):
        name = sf.get("field", "")
        selected = (sf.get("selected", "True") or "True").lower() == "true"
        rename = sf.get("rename")
        if name.startswith("*Unknown"):
            has_wildcard_keep = selected
            continue
        if not selected:
            dropped.append(name)
            continue
        escaped = name.replace("\\", "\\\\").replace('"', '\\"')
        if rename and rename != name:
            projections.append(f'col("{escaped}").alias("{rename}")')
        else:
            projections.append(f'col("{escaped}")')

    if not projections:
        ctx.flag(tool, "review", "Select tool kept no explicit fields; passed the DataFrame through unchanged.")
        return [(var, f"{var} = {src}")]

    if has_wildcard_keep:
        ctx.flag(
            tool,
            "review",
            "Select keeps unknown/dynamic fields (*Unknown). A DataFrame's column set is "
            "fixed at build time; explicit column list emitted instead.",
        )
    if dropped:
        ctx.flag(tool, "info", f"Dropped {len(dropped)} field(s): {', '.join(dropped[:8])}"
                 + (" ..." if len(dropped) > 8 else ""))

    cols = ", ".join(projections)
    return [(var, f"{var} = {src}.select({cols})")]


def emit_filter(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "Custom")
    if mode.lower() == "simple":
        # Real schema: Field/Operator/Operand nested under <Simple> (Operand
        # itself under <Simple><Operands>) — see the matching note in
        # emitters.py's emit_filter, found via the same real-file bug.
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
    # Alteryx sends NULL-predicate rows to the False anchor, not True — same
    # NULL-routing rule as the SQL emitter, expressed with F.coalesce/~.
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
        # Unlike raw SQL's 'SELECT *, expr AS target' (which errors on a
        # duplicate column if target already exists), Snowpark's
        # with_column() replaces an existing column of the same name in
        # place — the "Formula overwrites a field" bug class from the SQL
        # path structurally doesn't apply here.
        escaped = target.replace("\\", "\\\\").replace('"', '\\"')
        step_var = var if index == len(fields) else f"{var}_s{index}"
        lines.append((step_var, f'{step_var} = {current}.with_column("{escaped}", {result.code})'))
        current = step_var
    return lines


def emit_multi_row_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) \
        or "MultiRowResult"

    partition_fields = [f.get("field", "") for f in config.iterfind("GroupByFields/Field") if f.get("field")]
    partition_by = f"{', '.join(f'col({_py_str(g)})' for g in partition_fields)}" if partition_fields else None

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
            "F.lag/F.lead's NULL-when-missing default doesn't reproduce this; pass a third "
            "argument to lag/lead with the intended fill value.",
        )

    escaped = target.replace("\\", "\\\\").replace('"', '\\"')
    return [(var, f'{var} = {src}.with_column("{escaped}", {result.code})')]


def emit_generate_rows(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Generate Rows (a SQL WHILE loop, one output row per iteration) has no
    Snowpark DataFrame equivalent — there is no recursive-DataFrame
    primitive, only recursive SQL. Rather than leave this as a blocker
    (like GenerateRows' sibling tools that genuinely have no portable
    answer), this reuses the SQL target's own `WITH RECURSIVE` emitter
    almost verbatim: register the upstream DataFrame as a temp view so
    raw SQL can see it, run the same recursive CTE via session.sql(), and
    hand the resulting DataFrame back into the Snowpark chain. A hybrid,
    but a working one — SQL and Snowpark share one engine underneath."""
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    is_update = _attr_flag(config, "UpdateField")
    target = (_text(config, "UpdateField_Name") if is_update else _text(config, "CreateField_Name")) \
        or "GeneratedValue"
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

    ctx.flag(
        tool, "review",
        f"'{target}' has no native Snowpark DataFrame equivalent (no recursive-DataFrame "
        "primitive); emitted as a raw recursive SQL CTE run via session.sql() against a "
        "temp view of the upstream DataFrame. Most engines cap recursion depth (Snowflake "
        "defaults to 100 levels) — raise it if a source row needs to generate more rows "
        "than that.",
    )

    view_name = f"__gen_rows_input_{tool.tool_id}"
    cte_id = f"gen_rows_{tool.tool_id}"
    recursive_select = (
        f"SELECT {cte_id}.* EXCLUDE ({quoted_target}), ({loop_result.sql}) AS {quoted_target}\n"
        f"            FROM {cte_id}"
    )
    sql_text = (
        f"WITH RECURSIVE {cte_id} AS (\n"
        f"    SELECT * FROM (\n"
        f"        SELECT {view_name}.*, ({init_result.sql}) AS {quoted_target}\n"
        f"        FROM {view_name}\n"
        f"    ) _init\n"
        f"    WHERE ({cond_result.sql})\n"
        f"    UNION ALL\n"
        f"    SELECT * FROM (\n"
        f"        {recursive_select}\n"
        f"    ) _next\n"
        f"    WHERE ({cond_result.sql})\n"
        f")\n"
        f"SELECT * FROM {cte_id}"
    )
    escaped_sql = sql_text.replace('"""', '\\"\\"\\"')
    return [
        (f"{var}_view", f'{src}.create_or_replace_temp_view({_py_str(view_name)})'),
        (var, f'{var} = session.sql("""{escaped_sql}""")'),
    ]


def emit_text_input(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    config = tool.config
    fields = [f.get("name", "") for f in config.iterfind(".//Field")] if config is not None else []
    col_names = [f or f"col{i}" for i, f in enumerate(fields)]
    var = snowpark_var(tool)
    schema_repr = "[" + ", ".join(_py_str(c) for c in col_names) + "]"
    rows = []
    for record in (config.iterfind(".//r") if config is not None else []):
        values = [(c.text or "") for c in record.iterfind("c")]
        rows.append("(" + ", ".join(_py_str(v) for v in values) + ")")
    if not rows:
        ctx.flag(tool, "review", "Text Input had no readable rows; created an empty DataFrame.")
        return [(var, f"{var} = session.create_dataframe([], schema={schema_repr})")]
    ctx.known_schema[var] = col_names
    data_repr = "[" + ", ".join(rows) + "]"
    return [(var, f"{var} = session.create_dataframe({data_repr}, schema={schema_repr})")]


def emit_join(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    left = upstream.get("Left")
    right = upstream.get("Right")
    join_var = snowpark_var(tool, "Join")
    left_var = snowpark_var(tool, "Left")
    right_var = snowpark_var(tool, "Right")
    if not left or not right:
        ctx.flag(tool, "blocker", "Join is missing a Left or Right input.")
        return [(join_var, f"{join_var} = {left or right or 'MISSING_INPUT'}")]

    config = tool.config
    left_fields: list[str] = []
    right_fields: list[str] = []
    for info in (config.iterfind("JoinInfo") if config is not None else []):
        target = left_fields if info.get("connection") == "Left" else right_fields
        target.extend(f.get("field", "") for f in info.iterfind("Field"))

    if not left_fields or not right_fields:
        ctx.flag(
            tool, "blocker",
            "Join has no key fields on one or both sides (join by record position?). "
            "Emitted as a cross-join placeholder — write the join condition by hand.",
        )
        return [(join_var, f"{join_var} = {left}.cross_join({right})  # TODO: no join key fields found")]

    if len(left_fields) != len(right_fields):
        ctx.flag(
            tool, "review",
            f"Join has {len(left_fields)} left key field(s) but {len(right_fields)} right "
            "key field(s); only the first matching pairs are used. Verify manually.",
        )
    cond = " & ".join(
        f"({left}.col({_py_str(lf)}) == {right}.col({_py_str(rf)}))"
        for lf, rf in zip(left_fields, right_fields)
    )

    left_schema = ctx.schema_for(left)
    right_schema = ctx.schema_for(right)
    if left_schema is not None and right_schema is not None:
        left_set = set(left_schema)
        select_cols = [f"{left}.col({_py_str(c)})" for c in left_schema]
        right_names = []
        for c in right_schema:
            if c in left_set:
                alias = f"Right_{c}"
                select_cols.append(f"{right}.col({_py_str(c)}).alias({_py_str(alias)})")
                right_names.append(alias)
            else:
                select_cols.append(f"{right}.col({_py_str(c)})")
                right_names.append(c)
        join_line = f'{join_var} = {left}.join({right}, {cond}, how="inner").select({", ".join(select_cols)})'
        ctx.known_schema[join_var] = left_schema + right_names
    else:
        ctx.flag(
            tool, "review",
            "Alteryx renames duplicate right-side columns with a 'Right_' prefix; a plain "
            ".join() here raises an ambiguous-column error on shared names (upstream "
            "schema wasn't known, so this couldn't be resolved automatically).",
        )
        join_line = f'{join_var} = {left}.join({right}, {cond}, how="inner")'

    if left_schema is not None:
        ctx.known_schema[left_var] = left_schema
    if right_schema is not None:
        ctx.known_schema[right_var] = right_schema
    left_anti = f'{left_var} = {left}.join({right}, {cond}, how="leftanti")'
    right_anti = f'{right_var} = {right}.join({left}, {cond}, how="leftanti")'
    return [(join_var, join_line), (left_var, left_anti), (right_var, right_anti)]


_SNOWPARK_AGG_MAP = {
    "sum": "F.sum({field})",
    "count": "F.count({field})",
    "countdistinct": "F.count_distinct({field})",
    "countnonnull": "F.count({field})",
    "countnull": "F.sum(F.iff({field}.is_null(), F.lit(1), F.lit(0)))",
    "avg": "F.avg({field})",
    "min": "F.min({field})",
    "max": "F.max({field})",
    "first": "F.min({field})",
    "last": "F.max({field})",
    "stddev": "F.stddev({field})",
    "var": "F.variance({field})",
    "median": "F.median({field})",
    "concat": "F.listagg({field}, ', ')",
}


def emit_summarize(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    group_by: list[str] = []
    aggregates: list[str] = []
    output_names: list[str] = []

    for sf in (config.iterfind(".//SummarizeField") if config is not None else []):
        field_name = sf.get("field", "")
        col_ref = f"col({_py_str(field_name)})"
        action = (sf.get("action", "") or "").lower()
        alias = sf.get("rename") or f"{action}_{field_name}"
        output_names.append(alias if action != "groupby" or alias != field_name else field_name)
        if action == "groupby":
            group_by.append(col_ref)
            continue
        template = _SNOWPARK_AGG_MAP.get(action)
        if template is None:
            ctx.flag(tool, "review", f"Unmapped aggregate '{action}' on {field_name}.")
            aggregates.append(f"F.lit(None).alias({_py_str(alias)})")
            continue
        if action in ("first", "last"):
            ctx.flag(
                tool, "review",
                f"'{action}' on {field_name} depends on row order; MIN/MAX substituted.",
            )
        aggregates.append(f"{template.format(field=col_ref)}.alias({_py_str(alias)})")

    if not group_by and not aggregates:
        return [(var, f"{var} = {src}")]

    ctx.known_schema[var] = output_names
    if group_by:
        line = f"{var} = {src}.group_by({', '.join(group_by)}).agg({', '.join(aggregates)})"
    else:
        line = f"{var} = {src}.agg({', '.join(aggregates)})"
    return [(var, line)]


def emit_sort(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    parts = []
    for f in (config.iterfind(".//SortInfo/Field") if config is not None else []):
        direction = "desc" if (f.get("order", "") or "").lower().startswith("desc") else "asc"
        parts.append(f'col({_py_str(f.get("field", ""))}).{direction}()')
    _propagate_schema(ctx, src, var)
    if not parts:
        return [(var, f"{var} = {src}")]
    ctx.flag(
        tool, "info",
        "Sort order is not guaranteed to survive downstream operations here either; keep "
        "the final .sort() if it matters.",
    )
    return [(var, f"{var} = {src}.sort({', '.join(parts)})")]


def emit_unique(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    keys = [f.get("field", "") for f in (config.iterfind(".//Field") if config is not None else [])]
    unique_var = snowpark_var(tool, "Unique")
    duplicate_var = snowpark_var(tool, "Duplicate")
    if not keys:
        _propagate_schema(ctx, src, unique_var)
        return [(unique_var, f"{unique_var} = {src}.drop_duplicates()")]

    ctx.flag(tool, "review", "Unique picks the first row by input order; row_number() needs a deterministic order_by.")
    key_cols = ", ".join(f"col({_py_str(k)})" for k in keys)
    ranked_var = f"{snowpark_var(tool)}_ranked"
    ranked_line = (
        f'{ranked_var} = {src}.with_column("_rn", '
        f"F.row_number().over(Window.partition_by({key_cols}).order_by(F.lit(1))))"
    )
    _propagate_schema(ctx, src, unique_var)
    _propagate_schema(ctx, src, duplicate_var)
    unique_line = f'{unique_var} = {ranked_var}.filter(col("_rn") == 1).drop("_rn")'
    duplicate_line = f'{duplicate_var} = {ranked_var}.filter(col("_rn") > 1).drop("_rn")'
    return [(ranked_var, ranked_line), (unique_var, unique_line), (duplicate_var, duplicate_line)]


def emit_union(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    sources = [s for s in upstream.values() if s]
    var = snowpark_var(tool)
    if not sources:
        return [(var, f"{var} = None  # TODO: Union had no inputs")]
    ctx.flag(tool, "review", "Union assumes matching column names across inputs (union_all_by_name).")
    first, rest = sources[0], sources[1:]
    chain = "".join(f".union_all_by_name({s})" for s in rest)
    schema = ctx.schema_for(first)
    if schema is not None:
        ctx.known_schema[var] = schema
    return [(var, f"{var} = {first}{chain}")]


def emit_sample(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    mode = _text(config, "Mode", "First")
    n = _text(config, "N", "1")
    var = snowpark_var(tool)
    _propagate_schema(ctx, src, var)
    if mode.lower() not in ("first", ""):
        ctx.flag(
            tool, "review",
            f"Sample mode '{mode}' is not 'First N'; '.limit({n})' does not reproduce "
            "Alteryx's Last/Skip/1-of-every-N/percentage sampling. Rewrite by hand.",
        )
        return [(var, f"{var} = {src}.limit({n})  # TODO: Sample mode '{mode}' not translated")]
    return [(var, f"{var} = {src}.limit({n})")]


def emit_running_total(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    group_fields = [f.get("field", "") for f in config.iterfind("GroupByFields/Field") if f.get("field")]
    rt_fields = [f.get("field", "") for f in config.iterfind("RunningTotalFields/Field") if f.get("field")]
    if not rt_fields:
        return [(var, f"{var} = {src}")]

    ctx.flag(
        tool, "review",
        "Running Total uses a placeholder Window.order_by(F.lit(1)); Alteryx used physical "
        "stream order (usually the upstream Sort) — replace with the real ordering column(s).",
    )
    partition = f".partition_by({', '.join(f'col({_py_str(g)})' for g in group_fields)})" if group_fields else ""
    window = f"Window{partition}.order_by(F.lit(1))"
    lines = []
    current = src
    for i, field_name in enumerate(rt_fields, start=1):
        step_var = var if i == len(rt_fields) else f"{var}_s{i}"
        lines.append((step_var, f'{step_var} = {current}.with_column({_py_str(field_name)}, F.sum(col({_py_str(field_name)})).over({window}))'))
        current = step_var
    return lines


_RANK_MODE_MAP_SNOWPARK = {"ordinal": "F.row_number", "competition": "F.rank", "dense": "F.dense_rank"}


def emit_rank(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    mode = _attr(config, "RankingModes/Mode", default="Ordinal").lower()
    sort_fields = [
        (f.get("field", ""), f.get("order", "Ascending") or "Ascending")
        for f in config.iterfind("SortInfo/Field") if f.get("field")
    ]
    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    if not sort_fields:
        return [(var, f"{var} = {src}")]

    fn = _RANK_MODE_MAP_SNOWPARK.get(mode)
    if fn is None:
        ctx.flag(tool, "review", f"Rank mode '{mode}' has no direct mapping; row_number() used as a fallback.")
        fn = "F.row_number"
    order_terms = ", ".join(f'col({_py_str(f)}).{"desc" if o.lower().startswith("desc") else "asc"}()' for f, o in sort_fields)
    partition = f".partition_by({', '.join(f'col({_py_str(g)})' for g in group_fields)})" if group_fields else ""
    window = f"Window{partition}.order_by({order_terms})"
    ctx.flag(tool, "info", "Rank output field assumed to be named 'Rank'; verify against the source tool if this doesn't match.")
    return [(var, f'{var} = {src}.with_column("Rank", {fn}().over({window}))')]


def emit_tile(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    method = _text(config, "Method", "EqualRecords")
    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    partition = f".partition_by({', '.join(f'col({_py_str(g)})' for g in group_fields)})" if group_fields else ""

    if method != "EqualRecords":
        ctx.flag(
            tool, "blocker",
            f"Tile method '{method}' isn't translated (only EqualRecords -> ntile is mapped "
            "here); write by hand.",
        )
        return [(var, f"{var} = {src}  # TODO: Tile method '{method}' not translated")]

    num_tiles = _attr(config, "EqualRecords/NumTiles", default="1")
    sort_field = _text(config, "EqualRecords/EqualRecordsSortField")
    if not sort_field:
        ctx.flag(tool, "blocker", "Tile (EqualRecords) has no sort field configured; cannot determine tile order.")
        return [(var, f"{var} = {src}")]
    window = f"Window{partition}.order_by(col({_py_str(sort_field)}))"
    ctx.flag(tool, "info", "Tile output field assumed to be named 'Tile'; verify against the source tool if this doesn't match.")
    return [(var, f'{var} = {src}.with_column("Tile", F.ntile(F.lit({num_tiles})).over({window}))')]


def emit_text_to_columns(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Same 'Split to Columns' semantics as the SQL emitter, verified against
    the same real file. Uses F.builtin() for STRTOK/REGEXP_INSTR/SUBSTR
    rather than guessing at a direct Python wrapper's exact argument
    order/signature -- builtin() calls the identical underlying Snowflake
    SQL function the SQL target already uses, so behavior can't drift
    between the two targets."""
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
        ctx.flag(
            tool, "blocker",
            "Text To Columns has no Field/NumFields configured, or is in 'Split to Rows' "
            "mode (only 'Split to Columns' mode is translated here). Passed the row "
            "through unchanged.",
        )
        return [(var, f"{var} = {src}")]

    if error_handling.lower() != "last":
        ctx.flag(
            tool, "review",
            f"Text To Columns' ErrorHandling is '{error_handling}', not the verified "
            "'Last' case -- the last column is a plain token extraction (same as every "
            "other column) rather than a 'rest of the string' remainder.",
        )

    char_class = _regex_char_class(delims)
    field_col = f"col({_py_str(field)})"

    def token_expr(i: int) -> str:
        return f'F.builtin("strtok")({field_col}, {_py_str(delims)}, F.lit({i}))'

    def remainder_expr(skip: int) -> str:
        pos = (
            f'F.builtin("regexp_instr")({field_col}, {_py_str("[" + char_class + "]")}, '
            f"F.lit(1), F.lit({skip}), F.lit(1))"
        )
        return f'F.when({pos} == 0, F.lit(None)).otherwise(F.builtin("substr")({field_col}, {pos}))'

    lines = []
    current = src
    for i in range(1, num_fields + 1):
        target = f"{root_name}{i}"
        if i == num_fields and num_fields > 1 and error_handling.lower() == "last":
            expr = remainder_expr(num_fields - 1)
        else:
            expr = token_expr(i)
        step_var = var if i == num_fields else f"{var}_s{i}"
        lines.append((step_var, f'{step_var} = {current}.with_column({_py_str(target)}, {expr})'))
        current = step_var
    return lines


def emit_datetime(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    """Shares _translate_datetime_tool_format with the SQL emitter -- same
    format-mask vocabulary, same TO_DATE/TO_TIMESTAMP/TO_CHAR choice, called
    via F.builtin() since Snowpark pushes down to the identical Snowflake
    SQL functions."""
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


def emit_regex(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    field = _text(config, "Field")
    pattern = _attr(config, "RegExExpression")
    case_insensitive = _attr_flag(config, "CaseInsensitve")  # sic — Alteryx's own tag typo
    # Inline (?i) is the portable way to add case-insensitivity to a regex
    # pattern string itself, rather than guessing at a Snowpark function's
    # flags-argument name/position.
    pattern_literal = _py_str(("(?i)" if case_insensitive else "") + pattern)
    method = _text(config, "Method", "Match")
    field_ref = f"col({_py_str(field)})"

    if method == "Match":
        target = _text(config, "Match/Field") or f"{field}_Matched"
        return [(var, f'{var} = {src}.with_column({_py_str(target)}, {field_ref}.rlike({pattern_literal}))')]

    if method == "Replace":
        # Unlike raw SQL's 'SELECT *, expr AS field' (duplicate-column risk
        # unless the schema is known), Snowpark's with_column() replaces an
        # existing column of the same name in place regardless — no
        # schema-awareness dependency needed here at all.
        replacement = _py_str(_attr(config, "Replace", attr="expression"))
        expr = f"F.regexp_replace({field_ref}, {pattern_literal}, {replacement})"
        return [(var, f"{var} = {src}.with_column({_py_str(field)}, {expr})")]

    if method == "ParseSimple" and _attr_flag(config, "ParseSimple/SplitToRows"):
        ctx.flag(
            tool, "blocker",
            "RegEx Parse with 'split to rows' needs a row-generating transform (one row per "
            "match), structurally different from the other RegEx modes here — write by hand.",
        )
        return [(var, f"{var} = {src}  # TODO: RegEx split-to-rows not translated")]

    if method == "ParseSimple":
        num_fields = int(_attr(config, "ParseSimple/NumFields", default="1") or "1")
        group_names = [f"RegExOut{i}" for i in range(1, num_fields + 1)]
    else:
        group_names = [f.get("field", f"RegExOut{i}") for i, f in enumerate(config.iterfind("ParseComplex/Field"), start=1)]

    if not group_names:
        return [(var, f"{var} = {src}")]

    ctx.flag(
        tool, "review",
        "RegEx group extraction uses F.regexp_extract(value, pattern, idx) — verify this "
        "matches your installed Snowpark version's actual signature.",
    )
    current = src
    lines = []
    for i, name in enumerate(group_names, start=1):
        step_var = var if i == len(group_names) else f"{var}_s{i}"
        expr = f"F.regexp_extract({field_ref}, {pattern_literal}, {i})"
        lines.append((step_var, f"{step_var} = {current}.with_column({_py_str(name)}, {expr})"))
        current = step_var
    return lines


def emit_multi_field_formula(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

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
            tool, "review",
            "MultiFieldFormula includes *Unknown dynamic fields; a DataFrame's column set "
            "is fixed at build time, so only the explicitly listed fields were translated.",
        )

    expression_raw = _text(config, "Expression")
    if not fields or not expression_raw:
        return [(var, f"{var} = {src}")]

    copy_output = _attr_flag(config, "CopyOutput")
    addon = _text(config, "NewFieldAddOn")
    addon_is_prefix = _text(config, "NewFieldAddOnPos", "Suffix").lower() == "prefix"

    lines = []
    current = src
    for index, field_name in enumerate(fields, start=1):
        # Same placeholder substitution as the SQL emitter, on raw Alteryx
        # text before translation — the normal [Field]/"literal" pipeline
        # handles everything else, same as a plain Formula field.
        field_expr = (
            expression_raw.replace("[_CurrentField_]", f"[{field_name}]")
            .replace("[_CurrentFieldName_]", f'"{field_name}"')
        )
        result = ctx.translator.translate(field_expr)
        for warning in result.warnings:
            ctx.flag(tool, "review", f"{field_name}: {warning}")

        target = f"{addon}{field_name}" if (copy_output and addon_is_prefix) else (
            f"{field_name}{addon}" if copy_output else field_name
        )
        step_var = var if index == len(fields) else f"{var}_s{index}"
        lines.append((step_var, f'{step_var} = {current}.with_column({_py_str(target)}, {result.code})'))
        current = step_var
    return lines


def emit_cross_tab(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

    group_fields = [f.get("field", "") for f in config.iterfind("GroupFields/Field") if f.get("field")]
    header_field = _attr(config, "HeaderField", attr="field")
    data_field = _attr(config, "DataField", attr="field")
    method = (_attr(config, "Methods/Method", attr="method") or "Sum").lower()
    agg_template = _SNOWPARK_AGG_MAP.get(method, "F.sum({field})")

    # Same reasoning as the SQL emitter: the distinct pivot header values are
    # DATA, not structure, and only knowable here via Alteryx's own cached
    # resolved output schema.
    if tool.cached_output_source:
        group_cols = [f"col({_py_str(g)})" for g in group_fields]
        aggs = []
        resolved_names = []
        for col_name, source in tool.cached_output_source.items():
            match = _CROSSTAB_HEADER_SOURCE_RE.match(source or "")
            if not match:
                continue
            header_value = _py_str(match.group(1))
            case_expr = f"F.when(col({_py_str(header_field)}) == {header_value}, col({_py_str(data_field)}))"
            aggs.append(f"{agg_template.format(field=case_expr)}.alias({_py_str(col_name)})")
            resolved_names.append(col_name)
        if resolved_names:
            ctx.flag(
                tool, "info",
                "CrossTab pivot columns were resolved from Alteryx's cached output schema "
                "(the last-known distinct header values). Re-verify if the source data's "
                "distinct values may have changed since the workflow was last run.",
            )
            if group_cols:
                line = f"{var} = {src}.group_by({', '.join(group_cols)}).agg({', '.join(aggs)})"
            else:
                line = f"{var} = {src}.agg({', '.join(aggs)})"
            ctx.known_schema[var] = group_fields + resolved_names
            return [(var, line)]

    ctx.flag(
        tool, "blocker",
        "CrossTab pivots on the distinct values of a data column, which can't be known "
        "from the workflow's structure alone, and no cached output schema was found in "
        "this file to resolve them from. Provide the pivot columns by hand, or re-run "
        "the workflow in Designer (with a live connection) and re-export so Alteryx "
        "caches the resolved column list.",
    )
    return [(var, f"{var} = {src}  # TODO: CrossTab needs known pivot values (see report)")]


def emit_dynamic_rename(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    var = snowpark_var(tool)
    old_schema = ctx.schema_for(src)
    new_schema = tool.cached_output_schema
    if old_schema is not None and new_schema is not None and len(old_schema) == len(new_schema):
        cols = [
            f"col({_py_str(old)})" if old == new else f"col({_py_str(old)}).alias({_py_str(new)})"
            for old, new in zip(old_schema, new_schema)
        ]
        ctx.flag(
            tool, "info",
            "Dynamic Rename's column mapping was resolved from Alteryx's cached output "
            "schema (the last-known name mapping), paired positionally with the upstream "
            "schema. Re-verify if the mapping source data has changed since.",
        )
        ctx.known_schema[var] = new_schema
        return [(var, f"{var} = {src}.select({', '.join(cols)})")]

    ctx.flag(
        tool, "blocker",
        "Dynamic Rename resolves its old->new column mapping from data at runtime (a "
        "second input stream or a formula), which can't be known from the workflow's "
        "structure alone. No cached output schema (or no known upstream schema) was "
        "available to resolve it from — provide the rename mapping by hand.",
    )
    return [(var, f"{var} = {src}  # TODO: Dynamic Rename mapping not resolved")]


def emit_transpose(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    config = tool.config
    var = snowpark_var(tool)
    if config is None:
        return [(var, f"{var} = {src}")]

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
            "Transpose includes *Unknown dynamic fields; a DataFrame's column set is fixed "
            "at build time, so only the explicitly selected data fields were unpivoted.",
        )

    if not data_fields:
        return [(var, f"{var} = {src}")]

    key_cols = [f"col({_py_str(k)})" for k in key_fields]

    def branch(field_name: str) -> str:
        cols = key_cols + [
            f'F.lit({_py_str(field_name)}).alias("Name")',
            f'col({_py_str(field_name)}).alias("Value")',
        ]
        return f"{src}.select({', '.join(cols)})"

    chain = branch(data_fields[0])
    for f in data_fields[1:]:
        chain = f"{chain}.union_all_by_name({branch(f)})"
    ctx.known_schema[var] = key_fields + ["Name", "Value"]
    return [(var, f"{var} = {chain}")]


def emit_append_fields(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    target = upstream.get("Targets") or upstream.get("Target")
    source = upstream.get("Source")
    var = snowpark_var(tool)
    if not target or not source:
        ctx.flag(tool, "blocker", "Append Fields is missing a Target or Source input.")
        return [(var, f"{var} = {target or source or 'MISSING_INPUT'}")]
    ctx.flag(
        tool, "review",
        "Append Fields is a full cross join (cartesian product). Column-name collisions "
        "between Target and Source will raise an ambiguous-column error — resolve with "
        "explicit .select()/.alias() once the schema is known.",
    )
    return [(var, f"{var} = {target}.cross_join({source})")]


def emit_output(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = upstream.get("Input") or _only(upstream)
    var = snowpark_var(tool)
    destination = output_destination(tool)
    ctx.targets.append(destination)
    line = f"{var} = {src}.write.mode(\"overwrite\").save_as_table({_py_str(destination)})"
    return [(var, line)]


SNOWPARK_EMITTERS = {
    "Input": emit_input,
    "TextInput": emit_text_input,
    "Select": emit_select,
    "Filter": emit_filter,
    "Formula": emit_formula,
    "Join": emit_join,
    "Summarize": emit_summarize,
    "Sort": emit_sort,
    "Unique": emit_unique,
    "Union": emit_union,
    "Sample": emit_sample,
    "AppendFields": emit_append_fields,
    "RunningTotal": emit_running_total,
    "Rank": emit_rank,
    "Tile": emit_tile,
    "Transpose": emit_transpose,
    "CrossTab": emit_cross_tab,
    "DynamicRename": emit_dynamic_rename,
    "MultiFieldFormula": emit_multi_field_formula,
    "MultiRowFormula": emit_multi_row_formula,
    "GenerateRows": emit_generate_rows,
    "TextToColumns": emit_text_to_columns,
    "DateTime": emit_datetime,
    "RegEx": emit_regex,
    "Output": emit_output,
}


def _snowpark_passthrough(tool: Tool, upstream: dict[str, str], ctx: EmitContext):
    src = _only(upstream) or "MISSING_INPUT"
    var = snowpark_var(tool)
    ctx.flag(
        tool,
        "blocker",
        f"No Snowpark emitter for '{tool.kind}' in this proof-of-concept (only "
        f"{', '.join(SUPPORTED_SNOWPARK_KINDS)} are covered here). Passed the "
        "DataFrame through unchanged — logic here must be written by hand.",
    )
    return [(var, f"{var} = {src}  # TODO: {tool.kind} not translated (proof-of-concept scope)")]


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
    lineage = _render_lineage(workflow)
    report = _render_report(workflow, ctx, coverage, translated_tools, emitters=SNOWPARK_EMITTERS)
    return CompiledSnowpark(workflow=workflow, code=code, lineage=lineage, report=report,
                            issues=ctx.issues, coverage=coverage)


def _render_snowpark_script(workflow: Workflow, lines: list[tuple[str, str]]) -> str:
    header = (
        f'"""Generated from: {workflow.path.name}\n'
        f"Workflow: {workflow.name}\n\n"
        f"Proof-of-concept Snowpark output ({', '.join(SUPPORTED_SNOWPARK_KINDS)} only).\n"
        "REVIEW BEFORE RUNNING. See the accompanying issues for open items.\n"
        '"""\n\n'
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
