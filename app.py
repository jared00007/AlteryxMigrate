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
Covers straight-line clean → filter → join → rollup workflows, row-relative
logic (running totals, lag/lead, per-account date spines), and two tools most
migration tooling treats as unsolvable: **Cross Tab** (a real static pivot via
conditional aggregation, built from Alteryx's own cached output schema — not
a guess) and **Dynamic Rename** (same cached-schema trick). Both fall back to
an honest flagged blocker when that cache isn't in the file.

**Tier 2 — needs live data, not just structure:** Cross Tab / Dynamic Rename
*without* a cached schema in the file (re-run once in Designer with a live
connection to populate it), Dynamic Select (`FieldTypes` needs type-tracking,
`Formula` mode needs a per-field expression evaluator — neither built yet).

**Tier 3 — a real ceiling, not a todo:**
- **Macros** (especially iterative/batch macros) — currently detected and
  flagged, not inlined. Everything inside a macro is invisible to the report.
- **Spatial tools** (Buffer, Distance, Spatial Match) — no faithful SQL
  equivalent.
- **Predictive / R / Python / Reporting tools** — execute code or render
  documents, not a data transform. Out of scope by definition.
- **Control-flow tools** (Block Until Done, Detour) — procedural; breaks the
  "one DAG → one SQL statement" model this tool assumes.

Rule of thumb: pure clean/rollup pipelines land 90%+ automated today, often
100%. Workflows leaning on macros, spatial, or predictive tools are lower —
and no amount of SQL cleverness closes Tier 3, only a manual rewrite does.

**Snowpark target:** {len(SUPPORTED_SNOWPARK_KINDS)} of {len(SUPPORTED_KINDS)} SQL tools have
Snowpark parity ({", ".join(SUPPORTED_SNOWPARK_KINDS)}) — every SQL tool with real
translation logic. Only Dynamic Select isn't ported (it's diagnostic-only on the
SQL side too — flagged as a blocker there, not silently translated); it passes
through with a flagged TODO, same as the SQL path. Generate Rows is a hybrid: it
runs the same recursive SQL CTE via `session.sql(...)` against a temp view, since
Snowpark has no recursive-DataFrame primitive — every other tool is pure
Snowpark DataFrame API.
""")

uploaded = st.file_uploader("Upload a .yxmd or .yxmc file", type=["yxmd", "yxmc"])
target_label = st.radio(
    "Output target", ["SQL", "Snowpark Python"], horizontal=True
)
target = "snowpark" if target_label.startswith("Snowpark") else "sql"

if target == "sql":
    dialect_label = st.radio("Target SQL dialect", ["Snowflake", "Oracle"], horizontal=True)
    dialect = dialect_label.lower()
    quoted = st.checkbox("Quote identifiers")
else:
    st.caption(
        f"Snowpark output is Snowflake-only and covers {len(SUPPORTED_SNOWPARK_KINDS)} of "
        f"{len(SUPPORTED_KINDS)} tools (see above) — everything else passes through with a "
        "TODO, same as an unsupported tool in the SQL path."
    )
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
            st.download_button(
                f"Download .{language_ext}", language_code,
                file_name=f"{workflow.name}.{language_ext}",
            )
        with report_tab:
            st.markdown(compiled.report)
            st.download_button("Download report.md", compiled.report, file_name=f"{workflow.name}_report.md")
        with lineage_tab:
            st.markdown(compiled.lineage)
    finally:
        tmp_path.unlink(missing_ok=True)
