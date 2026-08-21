"""Tests for alteryx_migrate.

The expression cases matter most: these are the translations where a naive
conversion produces SQL that runs cleanly and returns wrong numbers.
"""

from pathlib import Path
import sys

from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alteryx_migrate.cli import compile_workflow
from alteryx_migrate.emitters import (
    EmitContext,
    emit_append_fields,
    emit_cross_tab,
    emit_datetime,
    emit_dynamic_rename,
    emit_dynamic_select,
    emit_filter,
    emit_formula,
    emit_generate_rows,
    emit_join,
    emit_multi_field_formula,
    emit_multi_row_formula,
    emit_passthrough,
    emit_rank,
    emit_regex,
    emit_running_total,
    emit_select,
    emit_sort,
    emit_text_to_columns,
    emit_tile,
    emit_transpose,
    emit_unique,
)
from alteryx_migrate.expressions import ExpressionTranslator
from alteryx_migrate.parser import Tool, Workflow, parse_workflow

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "sales_rollup.yxmd"


def tx(expression: str, **kwargs):
    return ExpressionTranslator(**kwargs).translate(expression)


def ctx_for(dialect: str = "snowflake") -> EmitContext:
    return EmitContext(workflow=Workflow(name="t", path=SAMPLE), translator=ExpressionTranslator(dialect=dialect))


def tool_with_config(kind: str, xml: str, tool_id: str = "1", cached_output_schema=None, cached_output_source=None) -> Tool:
    return Tool(
        tool_id=tool_id, plugin="", kind=kind, config=etree.fromstring(xml),
        cached_output_schema=cached_output_schema, cached_output_source=cached_output_source,
    )


# ----------------------------------------------------------------------
# expression translation
# ----------------------------------------------------------------------
def test_field_brackets_become_identifiers():
    assert tx("[Amount] > 100").sql == "Amount > 100"


def test_field_with_spaces_gets_quoted():
    assert tx("[Order Date]").sql == '"Order Date"'


def test_double_quoted_strings_become_single_quoted():
    assert tx('[Status] = "Active"').sql == "Status = 'Active'"


def test_apostrophe_in_literal_is_escaped():
    assert tx('"O\'Brien"').sql == "'O''Brien'"


def test_pipe_pipe_is_logical_or_not_concat():
    # The highest-value assertion in the suite.
    assert tx("[A] > 1 || [B] > 2").sql == "A > 1 OR B > 2"


def test_double_ampersand_is_and():
    assert tx("[A] > 1 && [B] > 2").sql == "A > 1 AND B > 2"


def test_bang_equals_becomes_ansi_not_equal():
    assert tx('[Status] != "X"').sql == "Status <> 'X'"


def test_bang_becomes_not():
    assert tx("!IsNull([X])").sql == "NOT (X IS NULL)"


def test_iif_becomes_case():
    assert tx('IIF([A] > 1, "big", "small")').sql == "CASE WHEN A > 1 THEN 'big' ELSE 'small' END"


def test_keyword_if_then_else_becomes_case():
    got = tx('IF [A] > 1 THEN "big" ELSE "small" ENDIF').sql
    assert got == "CASE WHEN A > 1 THEN 'big' ELSE 'small' END"


def test_elseif_chain():
    got = tx('IF [A] > 2 THEN "hi" ELSEIF [A] > 1 THEN "mid" ELSE "lo" ENDIF').sql
    assert got == "CASE WHEN A > 2 THEN 'hi' WHEN A > 1 THEN 'mid' ELSE 'lo' END"


def test_substring_is_reindexed_from_zero_to_one():
    assert tx("Substring([Name], 0, 3)").sql == "SUBSTR(Name, 1, 3)"


def test_substring_with_expression_start_is_shifted_safely():
    assert tx("Substring([Name], [Pos], 3)").sql == "SUBSTR(Name, (Pos) + 1, 3)"


def test_datetimediff_argument_order_is_reversed():
    # Alteryx: DateTimeDiff(end, start, unit). SQL: DATEDIFF(unit, start, end).
    assert tx('DateTimeDiff([Ship], [Order], "days")').sql == "DATEDIFF(days, Order, Ship)"


def test_datetimeadd_reorders_and_unquotes_unit():
    assert tx('DateTimeAdd([D], 7, "days")').sql == "DATEADD(days, 7, D)"


def test_nested_functions():
    assert tx("Uppercase(Trim([Status]))").sql == "UPPER(TRIM(Status))"


def test_multirow_reference_is_flagged_not_silently_wrong():
    result = tx("[Row-1:Total] + [Total]")
    assert "TODO multi-row" in result.sql
    assert any("multi-row" in w.lower() for w in result.warnings)


def test_unknown_function_warns_and_passes_through():
    result = tx("SomeCustomThing([A])")
    assert "SomeCustomThing" in result.sql
    assert any("Unmapped function" in w for w in result.warnings)


def test_plus_operator_warns_about_concat_ambiguity():
    assert any("concatenation" in w for w in tx('[A] + "x"').warnings)


def test_whitespace_inside_literal_is_preserved():
    assert tx('"A  B"').sql == "'A  B'"


def test_quoted_identifier_mode():
    assert tx("[Amount]", quote_identifiers=True).sql == '"Amount"'


# ----------------------------------------------------------------------
# parsing
# ----------------------------------------------------------------------
def test_parses_all_nodes_and_edges():
    wf = parse_workflow(SAMPLE)
    assert len(wf.tools) == 10
    assert len(wf.edges) == 9
    assert wf.name == "Sales Regional Rollup"


def test_tool_kinds_are_normalised():
    wf = parse_workflow(SAMPLE)
    assert wf.tools["1"].kind == "Input"
    assert wf.tools["3"].kind == "Select"
    assert wf.tools["10"].kind == "Output"


def test_topological_order_respects_dependencies():
    wf = parse_workflow(SAMPLE)
    order = wf.topological_order()
    assert order.index("1") < order.index("3") < order.index("4")
    assert order.index("5") < order.index("6")
    assert order.index("2") < order.index("6")


# ----------------------------------------------------------------------
# end-to-end
# ----------------------------------------------------------------------
def test_compiles_and_reports_coverage():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert compiled.coverage == 100.0  # every tool in the sample has an emitter


def test_dotted_table_name_is_not_treated_as_a_file():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "SELECT * FROM ANALYTICS.PROD.DIM_CUSTOMER" in compiled.sql
    assert "RAW.ANALYTICS_PROD" not in compiled.sql


def test_csv_input_becomes_a_landing_table_with_a_flag():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "RAW.TRANSACTIONS" in compiled.sql
    assert any("no warehouse equivalent" in i.message for i in compiled.issues)


def test_select_rename_is_applied():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "Amount AS AmountUSD" in compiled.sql
    assert "InternalNotes" not in compiled.sql.split("t3_select")[1].split(")")[0]


def test_filter_false_branch_routes_nulls_correctly():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "NOT COALESCE(" in compiled.sql


def test_formula_fields_are_layered_so_they_can_reference_each_other():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "t5_formula_s1" in compiled.sql and "t5_formula_s2" in compiled.sql


def test_summarize_produces_group_by():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "GROUP BY Region, TxnTier" in compiled.sql
    assert "SUM(AmountUSD) AS TotalRevenue" in compiled.sql


def test_unsupported_tool_becomes_flagged_passthrough():
    # A synthetic tool kind with no emitter, rather than relying on the
    # sample workflow happening to contain an unsupported one — every tool
    # in samples/sales_rollup.yxmd is now covered.
    workflow = Workflow(name="t", path=SAMPLE)
    tool = Tool(tool_id="1", plugin="SomeVendor.Transpose.Transpose", kind="Transpose", config=None)
    ctx = EmitContext(workflow=workflow, translator=ExpressionTranslator())
    ctes = emit_passthrough(tool, {"Input": "src"}, ctx)
    assert "TODO: Transpose" in ctes[0][1]
    assert any(i.severity == "blocker" for i in ctx.issues)


def test_output_tool_produces_ctas():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "CREATE OR REPLACE TABLE ANALYTICS.PROD.RPT_REGION_ROLLUP AS" in compiled.sql


def test_report_contains_inventory_and_checklist():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert "Automated coverage" in compiled.report
    assert "Validation checklist" in compiled.report
    assert "MultiRowFormula" in compiled.report


def test_lineage_is_valid_mermaid():
    compiled = compile_workflow(parse_workflow(SAMPLE))
    assert compiled.lineage.startswith("```mermaid")
    assert "flowchart LR" in compiled.lineage
    assert "n1 --> n3" in compiled.lineage


# ----------------------------------------------------------------------
# Oracle dialect
# ----------------------------------------------------------------------
def test_oracle_left_right_use_substr():
    assert tx("Left([Name], 3)", dialect="oracle").sql == "SUBSTR(Name, 1, 3)"
    assert tx("Right([Name], 3)", dialect="oracle").sql == "SUBSTR(Name, -(3))"


def test_oracle_contains_uses_instr():
    assert tx('Contains([Name], "Corp")', dialect="oracle").sql == "(INSTR(Name, 'Corp') > 0)"


def test_oracle_datetimediff_has_no_datediff_function():
    got = tx('DateTimeDiff([Ship], [Order], "days")', dialect="oracle").sql
    assert got == "(Ship - Order)"
    assert "DATEDIFF" not in got


def test_oracle_datetimeadd_months_uses_add_months():
    assert tx('DateTimeAdd([D], 1, "months")', dialect="oracle").sql == "ADD_MONTHS(D, 1)"


def test_oracle_year_month_day_use_extract():
    assert tx("DateTimeYear([D])", dialect="oracle").sql == "EXTRACT(YEAR FROM D)"


def test_oracle_reversestring_flagged_not_silently_wrong():
    result = tx("ReverseString([Name])", dialect="oracle")
    assert "TODO: no oracle equivalent" in result.sql
    assert any("no built-in oracle equivalent" in w for w in result.warnings)


def test_snowflake_dialect_unaffected_by_oracle_additions():
    # left/right stay Snowflake's own LEFT/RIGHT, not Oracle's SUBSTR form.
    assert tx("Left([Name], 3)").sql == "LEFT(Name, 3)"


def test_in_operator_does_not_warn_as_unmapped_function():
    result = tx('[Status] IN ("A", "B")')
    assert not any("Unmapped function" in w for w in result.warnings)
    assert result.sql == "Status IN('A', 'B')"


# ----------------------------------------------------------------------
# emit_unique dialect awareness
# ----------------------------------------------------------------------
def test_unique_uses_exclude_on_snowflake():
    tool = tool_with_config("Unique", "<Configuration><Field field='CustomerID'/></Configuration>")
    ctes = emit_unique(tool, {"Input": "src"}, ctx_for("snowflake"))
    bodies = "\n".join(body for _, body in ctes)
    assert "EXCLUDE (_rn)" in bodies


def test_unique_leaves_rn_and_flags_on_oracle():
    tool = tool_with_config("Unique", "<Configuration><Field field='CustomerID'/></Configuration>")
    ctx = ctx_for("oracle")
    ctes = emit_unique(tool, {"Input": "src"}, ctx)
    bodies = "\n".join(body for _, body in ctes)
    assert "EXCLUDE" not in bodies
    assert "_rn" in bodies
    assert any("no SELECT * EXCLUDE" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# MultiRowFormula
# ----------------------------------------------------------------------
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


def test_multi_row_formula_quotes_spaced_alias():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Start Range</CreateField_Name>
          <Expression>[Row-1:Value]</Expression>
        </Configuration>
    """)
    body = emit_multi_row_formula(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'AS "Start Range"' in body


def test_multi_row_formula_partitions_by_group_fields():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Prev</CreateField_Name>
          <Expression>[Row-1:Value]</Expression>
          <GroupByFields><Field field="CustomerID"/></GroupByFields>
        </Configuration>
    """)
    body = emit_multi_row_formula(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "PARTITION BY CustomerID" in body


# ----------------------------------------------------------------------
# MultiFieldFormula
# ----------------------------------------------------------------------
def test_multi_field_formula_applies_expression_per_field():
    tool = tool_with_config("MultiFieldFormula", """
        <Configuration>
          <Fields><Field name="Jan"/><Field name="Feb"/></Fields>
          <CopyOutput value="False"/>
          <Expression>[_CurrentField_] * 2</Expression>
        </Configuration>
    """)
    ctx = ctx_for()
    ctes = emit_multi_field_formula(tool, {"Input": "src"}, ctx)
    bodies = "\n".join(body for _, body in ctes)
    assert "Jan * 2 AS Jan" in bodies
    assert "Feb * 2 AS Feb" in bodies
    assert any("overwrites an existing field" in i.message for i in ctx.issues)


def test_multi_field_formula_copy_output_adds_suffix():
    tool = tool_with_config("MultiFieldFormula", """
        <Configuration>
          <Fields><Field name="Jan"/></Fields>
          <CopyOutput value="True"/>
          <NewFieldAddOn>_pct</NewFieldAddOn>
          <NewFieldAddOnPos>Suffix</NewFieldAddOnPos>
          <Expression>[_CurrentField_] / 100</Expression>
        </Configuration>
    """)
    body = emit_multi_field_formula(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "AS Jan_pct" in body


def test_multi_field_formula_skips_unselected_and_wildcard_fields():
    tool = tool_with_config("MultiFieldFormula", """
        <Configuration>
          <Fields>
            <Field name="Jan"/>
            <Field name="Excluded" selected="False"/>
            <Field name="*Unknown"/>
          </Fields>
          <CopyOutput value="False"/>
          <Expression>[_CurrentField_] * 2</Expression>
        </Configuration>
    """)
    ctx = ctx_for()
    ctes = emit_multi_field_formula(tool, {"Input": "src"}, ctx)
    bodies = "\n".join(body for _, body in ctes)
    assert "Excluded" not in bodies
    assert any("*Unknown" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# Generate Rows
# ----------------------------------------------------------------------
def test_generate_rows_emits_recursive_cte():
    tool = tool_with_config("GenerateRows", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>DayNum</CreateField_Name>
          <Expression_Init>1</Expression_Init>
          <Expression_Cond>DayNum &lt;= 5</Expression_Cond>
          <Expression_Loop>DayNum + 1</Expression_Loop>
        </Configuration>
    """)
    ctx = ctx_for()
    ctes = emit_generate_rows(tool, {"Input": "src"}, ctx)
    body = ctes[0][1]
    assert "UNION ALL" in body
    assert "DayNum <= 5" in body
    assert "DayNum + 1" in body
    assert ctx.needs_recursive_with is True


def test_generate_rows_flips_with_recursive_header():
    compiled = compile_workflow(parse_workflow(
        Path(__file__).resolve().parents[1] / "samples" / "community" / "challenge_106_atcodedog05_Solution.yxmd"
    ))
    assert compiled.sql.lstrip().startswith("-- ")
    with_line = [line for line in compiled.sql.splitlines() if line.startswith("WITH")][0]
    assert with_line == "WITH RECURSIVE"


def test_generate_rows_oracle_flags_exclude_gap():
    tool = tool_with_config("GenerateRows", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>DayNum</CreateField_Name>
          <Expression_Init>1</Expression_Init>
          <Expression_Cond>DayNum &lt;= 5</Expression_Cond>
          <Expression_Loop>DayNum + 1</Expression_Loop>
        </Configuration>
    """)
    ctx = ctx_for("oracle")
    body = emit_generate_rows(tool, {"Input": "src"}, ctx)[0][1]
    assert "EXCLUDE" not in body
    assert any("no SELECT * EXCLUDE" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# Append Fields
# ----------------------------------------------------------------------
def test_append_fields_cross_joins_target_and_source():
    tool = tool_with_config("AppendFields", "<Configuration><CartesianMode>Error</CartesianMode></Configuration>")
    ctx = ctx_for()
    body = emit_append_fields(tool, {"Targets": "tgt", "Source": "src"}, ctx)[0][1]
    assert "CROSS JOIN" in body
    assert "tgt" in body and "src" in body
    assert any("cross join" in i.message.lower() for i in ctx.issues)


def test_append_fields_missing_input_is_blocker():
    tool = tool_with_config("AppendFields", "<Configuration/>")
    ctx = ctx_for()
    emit_append_fields(tool, {"Targets": "tgt"}, ctx)
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# RegEx tool
# ----------------------------------------------------------------------
def _regex_config(method):
    return f"""
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(\\d+)"/>
          <CaseInsensitve value="True"/>
          <Method>{method}</Method>
          <Replace expression="X"/>
          <ParseSimple><SplitToRows value="False"/><NumFields value="2"/></ParseSimple>
          <ParseComplex>
            <Field field="Out1"/>
            <Field field="Out2"/>
          </ParseComplex>
          <Match><Field>Name_Matched</Field></Match>
        </Configuration>
    """


def test_regex_match_uses_rlike_on_snowflake():
    tool = tool_with_config("RegEx", _regex_config("Match"))
    body = emit_regex(tool, {"Input": "src"}, ctx_for("snowflake"))[0][1]
    assert "RLIKE(Name, '(\\\\d+)', 'i')" in body  # doubled backslash: Snowflake literal escaping
    assert 'AS Name_Matched' in body


def test_regex_match_uses_regexp_like_on_oracle():
    tool = tool_with_config("RegEx", _regex_config("Match"))
    body = emit_regex(tool, {"Input": "src"}, ctx_for("oracle"))[0][1]
    assert "REGEXP_LIKE(Name, '(\\d+)', 'i')" in body


def test_regex_oracle_does_not_double_backslashes():
    # A backreference like \1 must survive as a single backslash on Oracle —
    # doubling it (correct for Snowflake) silently breaks the pattern there.
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(.)\\1"/>
          <Method>Match</Method>
          <Match><Field>Dup</Field></Match>
        </Configuration>
    """)
    body = emit_regex(tool, {"Input": "src"}, ctx_for("oracle"))[0][1]
    assert "'(.)\\1'" in body
    assert "\\\\1" not in body


def test_regex_snowflake_doubles_backslashes():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(.)\\1"/>
          <Method>Match</Method>
          <Match><Field>Dup</Field></Match>
        </Configuration>
    """)
    body = emit_regex(tool, {"Input": "src"}, ctx_for("snowflake"))[0][1]
    assert "\\\\1" in body


def test_regex_parse_complex_extracts_named_groups():
    tool = tool_with_config("RegEx", _regex_config("ParseComplex"))
    body = emit_regex(tool, {"Input": "src"}, ctx_for("snowflake"))[0][1]
    assert "AS Out1" in body and "AS Out2" in body
    assert "REGEXP_SUBSTR(Name, '(\\\\d+)', 1, 1, 'ei', 1)" in body
    assert "REGEXP_SUBSTR(Name, '(\\\\d+)', 1, 1, 'ei', 2)" in body


def test_regex_split_to_rows_is_flagged_not_faked():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(\\d+)"/>
          <Method>ParseSimple</Method>
          <ParseSimple><SplitToRows value="True"/><NumFields value="2"/></ParseSimple>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_regex(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# Running Total / Rank / Tile
# ----------------------------------------------------------------------
def test_running_total_sums_over_partition():
    tool = tool_with_config("RunningTotal", """
        <Configuration>
          <GroupByFields><Field field="Region"/></GroupByFields>
          <RunningTotalFields><Field field="Amount"/></RunningTotalFields>
        </Configuration>
    """)
    body = emit_running_total(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "SUM(Amount) OVER (PARTITION BY Region ORDER BY 1) AS Amount" in body


def test_rank_ordinal_uses_row_number():
    tool = tool_with_config("Rank", """
        <Configuration>
          <RankingModes><Mode value="Ordinal"/></RankingModes>
          <SortInfo><Field field="Score" order="Descending"/></SortInfo>
          <GroupFields/>
        </Configuration>
    """)
    body = emit_rank(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "ROW_NUMBER() OVER (ORDER BY Score DESC) AS Rank" in body


def test_rank_dense_mode_maps_to_dense_rank():
    tool = tool_with_config("Rank", """
        <Configuration>
          <RankingModes><Mode value="Dense"/></RankingModes>
          <SortInfo><Field field="Score" order="Ascending"/></SortInfo>
        </Configuration>
    """)
    body = emit_rank(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "DENSE_RANK() OVER" in body


def test_tile_equal_records_uses_ntile():
    tool = tool_with_config("Tile", """
        <Configuration>
          <Method>EqualRecords</Method>
          <EqualRecords><NumTiles value="4"/><EqualRecordsSortField>Spend</EqualRecordsSortField></EqualRecords>
          <GroupFields/>
        </Configuration>
    """)
    body = emit_tile(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "NTILE(4) OVER (ORDER BY Spend) AS Tile" in body


def test_tile_unsupported_method_is_flagged_not_faked():
    tool = tool_with_config("Tile", """
        <Configuration>
          <Method>SmartTile</Method>
          <GroupFields/>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_tile(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# Numeric-looking field names: an unquoted bare integer in SQL is a literal
# (or, in ORDER BY, a positional reference) — not a column reference. A real
# downloaded Advent-of-Code workflow had columns literally named "1"/"2" and
# exposed this across every emitter that splices a raw field name into SQL.
# ----------------------------------------------------------------------
def test_select_quotes_numeric_field_name():
    tool = tool_with_config("Select", """
        <Configuration><SelectFields>
          <SelectField field="2" selected="True"/>
        </SelectFields></Configuration>
    """)
    body = emit_select(tool, {"Input": "src"}, ctx_for())[0][1]
    assert '"2"' in body


def test_sort_quotes_numeric_field_name():
    tool = tool_with_config("Sort", '<Configuration><SortInfo><Field field="2" order="Ascending"/></SortInfo></Configuration>')
    body = emit_sort(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'ORDER BY "2"' in body


def test_unique_quotes_numeric_field_name():
    tool = tool_with_config("Unique", '<Configuration><Field field="2"/></Configuration>')
    body = emit_unique(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'PARTITION BY "2"' in body


def test_rank_quotes_numeric_field_name():
    tool = tool_with_config("Rank", """
        <Configuration>
          <RankingModes><Mode value="Ordinal"/></RankingModes>
          <SortInfo><Field field="2" order="Ascending"/></SortInfo>
        </Configuration>
    """)
    body = emit_rank(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'ORDER BY "2"' in body
    assert "ORDER BY 2 " not in body and not body.rstrip().endswith("ORDER BY 2")


# ----------------------------------------------------------------------
# Schema awareness — reading Alteryx's cached MetaInfo, propagating known
# schemas through the DAG, and using that to fix duplicate-column risk with
# a real explicit column list instead of just a flagged warning.
# ----------------------------------------------------------------------
def test_parser_reads_cached_output_schema():
    wf = parse_workflow(SAMPLE)  # sales_rollup.yxmd has no MetaInfo cache
    assert wf.tools["1"].cached_output_schema is None

    xml = """<?xml version="1.0"?>
    <AlteryxDocument yxmdVer="2021.1">
      <Nodes>
        <Node ToolID="1">
          <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
          <Properties>
            <Configuration><File>RAW.T</File></Configuration>
            <MetaInfo connection="Output">
              <RecordInfo>
                <Field name="ID" source="x" type="Int32"/>
                <Field name="Name" source="x" type="V_String"/>
              </RecordInfo>
            </MetaInfo>
          </Properties>
        </Node>
      </Nodes>
      <Connections></Connections>
      <Properties><MetaInfo><Name>t</Name></MetaInfo></Properties>
    </AlteryxDocument>
    """
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".yxmd", delete=False, mode="w") as f:
        f.write(xml)
        path = f.name
    wf2 = parse_workflow(path)
    assert wf2.tools["1"].cached_output_schema == ["ID", "Name"]
    Path(path).unlink()


def test_formula_uses_explicit_columns_when_schema_known():
    tool = tool_with_config("Formula", '<Configuration><FormulaFields><FormulaField field="Amount" expression="[Amount]*1.1"/></FormulaFields></Configuration>')
    ctx = ctx_for()
    ctx.known_schema["src"] = ["ID", "Amount", "Status"]
    body = emit_formula(tool, {"Input": "src"}, ctx)[0][1]
    assert "SELECT *" not in body
    assert "Amount*1.1 AS Amount" in body
    assert not any("duplicate column" in i.message for i in ctx.issues)


def test_formula_falls_back_to_flagged_star_when_schema_unknown():
    tool = tool_with_config("Formula", '<Configuration><FormulaFields><FormulaField field="Amount" expression="[Amount]*1.1"/></FormulaFields></Configuration>')
    ctx = ctx_for()
    body = emit_formula(tool, {"Input": "src"}, ctx)[0][1]
    assert "SELECT\n        *," in body
    assert any("duplicate column" in i.message for i in ctx.issues)


def test_filter_propagates_schema_unchanged():
    tool = tool_with_config("Filter", '<Configuration><Mode>Custom</Mode><Expression>[Amount] &gt; 100</Expression></Configuration>')
    ctx = ctx_for()
    ctx.known_schema["src"] = ["ID", "Amount"]
    ctes = emit_filter(tool, {"Input": "src"}, ctx)
    true_name = ctes[0][0]
    assert ctx.known_schema[true_name] == ["ID", "Amount"]


def test_join_prefixes_colliding_right_columns_when_schema_known():
    tool = tool_with_config("Join", """
        <Configuration>
          <JoinInfo connection="Left"><Field field="ID"/></JoinInfo>
          <JoinInfo connection="Right"><Field field="ID"/></JoinInfo>
        </Configuration>
    """)
    ctx = ctx_for()
    ctx.known_schema["left_src"] = ["ID", "Name", "Status"]
    ctx.known_schema["right_src"] = ["ID", "Status", "Region"]
    ctes = emit_join(tool, {"Left": "left_src", "Right": "right_src"}, ctx)
    join_name, join_body = ctes[0]
    assert "l.*, r.*" not in join_body
    assert "r.Status AS Right_Status" in join_body
    assert "r.ID AS Right_ID" in join_body
    assert "r.Region" in join_body and "r.Region AS" not in join_body
    assert ctx.known_schema[join_name] == ["ID", "Name", "Status", "Right_ID", "Right_Status", "Region"]


def test_join_falls_back_to_flagged_star_when_schema_unknown():
    tool = tool_with_config("Join", """
        <Configuration>
          <JoinInfo connection="Left"><Field field="ID"/></JoinInfo>
          <JoinInfo connection="Right"><Field field="ID"/></JoinInfo>
        </Configuration>
    """)
    ctx = ctx_for()
    join_body = emit_join(tool, {"Left": "left_src", "Right": "right_src"}, ctx)[0][1]
    assert "l.*, r.*" in join_body
    assert any("Right_" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# Transpose / CrossTab / DynamicRename / DynamicSelect
# ----------------------------------------------------------------------
def test_transpose_unions_selected_data_fields():
    tool = tool_with_config("Transpose", """
        <Configuration>
          <KeyFields><Field field="ID"/></KeyFields>
          <DataFields>
            <Field field="Jan" selected="True"/>
            <Field field="Feb" selected="True"/>
            <Field field="Skip" selected="False"/>
          </DataFields>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_transpose(tool, {"Input": "src"}, ctx)[0][1]
    assert "'Jan' AS Name, Jan AS Value" in body
    assert "'Feb' AS Name, Feb AS Value" in body
    assert "Skip" not in body
    assert "UNION ALL" in body


def test_crosstab_uses_cached_schema_for_real_pivot():
    tool = tool_with_config(
        "CrossTab",
        """
        <Configuration>
          <GroupFields><Field field="ID"/></GroupFields>
          <HeaderField field="Category"/>
          <DataField field="Amount"/>
          <Methods><Method method="Sum"/></Methods>
        </Configuration>
        """,
        cached_output_schema=["ID", "food", "travel"],
        cached_output_source={
            "ID": "CrossTab:Group:Sum:",
            "food": "CrossTab:Header:Category:food:Sum:",
            "travel": "CrossTab:Header:Category:travel:Sum:",
        },
    )
    ctx = ctx_for()
    body = emit_cross_tab(tool, {"Input": "src"}, ctx)[0][1]
    assert "SUM(CASE WHEN Category = 'food' THEN Amount ELSE NULL END) AS food" in body
    assert "SUM(CASE WHEN Category = 'travel' THEN Amount ELSE NULL END) AS travel" in body
    assert "GROUP BY ID" in body


def test_crosstab_without_cache_is_flagged_not_faked():
    tool = tool_with_config("CrossTab", """
        <Configuration>
          <GroupFields><Field field="ID"/></GroupFields>
          <HeaderField field="Category"/>
          <DataField field="Amount"/>
          <Methods><Method method="Sum"/></Methods>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_cross_tab(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


def test_dynamic_rename_pairs_cached_schema_positionally():
    tool = tool_with_config("DynamicRename", "<Configuration/>", cached_output_schema=["ID", "Jan Sales"])
    ctx = ctx_for()
    ctx.known_schema["src"] = ["ID", "Jan_Sales"]
    body = emit_dynamic_rename(tool, {"Input": "src"}, ctx)[0][1]
    assert 'Jan_Sales AS "Jan Sales"' in body
    assert "ID" in body


def test_dynamic_rename_without_cache_is_flagged_not_faked():
    tool = tool_with_config("DynamicRename", "<Configuration/>")
    ctx = ctx_for()
    body = emit_dynamic_rename(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


def test_dynamic_select_is_flagged_not_faked():
    tool = tool_with_config("DynamicSelect", "<Configuration><Mode>Formula</Mode></Configuration>")
    ctx = ctx_for()
    body = emit_dynamic_select(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# Filter Simple-mode unary operators (IsNull/IsNotNull) — real-file
# regression: these carry no right-hand operand at all, unlike every other
# Simple-mode operator, and the original code built "[Field] IsNotNull",
# which isn't valid Alteryx expression syntax and passed through untranslated.
# ----------------------------------------------------------------------
def test_filter_simple_mode_isnotnull_has_no_bare_operand():
    tool = tool_with_config("Filter", """
        <Configuration>
          <Mode>Simple</Mode>
          <Simple>
            <Operator>IsNotNull</Operator>
            <Field>OriginalName</Field>
            <Operands><Operand></Operand></Operands>
          </Simple>
        </Configuration>
    """)
    body = emit_filter(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "IsNotNull" not in body
    assert "NOT (OriginalName IS NULL)" in body


def test_filter_simple_mode_isnull_has_no_bare_operand():
    tool = tool_with_config("Filter", """
        <Configuration>
          <Mode>Simple</Mode>
          <Simple>
            <Operator>IsNull</Operator>
            <Field>OriginalName</Field>
            <Operands><Operand></Operand></Operands>
          </Simple>
        </Configuration>
    """)
    body = emit_filter(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "(OriginalName IS NULL)" in body


# ----------------------------------------------------------------------
# Text To Columns
# ----------------------------------------------------------------------
def _t2c_tool(tool_id="1"):
    return tool_with_config("TextToColumns", """
        <Configuration>
          <Field>Field_1</Field>
          <ErrorHandling>Last</ErrorHandling>
          <RootName>Col</RootName>
          <Delimeters value=","/>
          <NumFields value="3"/>
          <Flags value="0"/>
        </Configuration>
    """, tool_id=tool_id)


def test_text_to_columns_splits_into_named_fields_snowflake():
    ctes = emit_text_to_columns(_t2c_tool(), {"Input": "src"}, ctx_for("snowflake"))
    bodies = "\n".join(body for _, body in ctes)
    assert "STRTOK(Field_1, ',', 1) AS Col1" in bodies
    assert "STRTOK(Field_1, ',', 2) AS Col2" in bodies


def test_text_to_columns_last_field_is_the_remainder_not_a_single_token():
    # ErrorHandling=Last: the final column gets everything after the
    # (NumFields-1)th delimiter, not just the next token -- verified
    # against a real downloaded workflow's documented expected output.
    ctes = emit_text_to_columns(_t2c_tool(), {"Input": "src"}, ctx_for("snowflake"))
    body = ctes[-1][1]
    assert "REGEXP_INSTR(Field_1, '[' || ',' || ']', 1, 2, 1)" in body
    assert "AS Col3" in body


def test_text_to_columns_oracle_uses_regexp_substr_not_strtok():
    ctes = emit_text_to_columns(_t2c_tool(), {"Input": "src"}, ctx_for("oracle"))
    bodies = "\n".join(body for _, body in ctes)
    assert "STRTOK" not in bodies
    assert "REGEXP_SUBSTR(Field_1, '[^' || ',' || ']+', 1, 1)" in bodies


def test_text_to_columns_flags_unverified_error_handling():
    tool = tool_with_config("TextToColumns", """
        <Configuration>
          <Field>Field_1</Field>
          <ErrorHandling>Drop</ErrorHandling>
          <RootName>Col</RootName>
          <Delimeters value=","/>
          <NumFields value="2"/>
        </Configuration>
    """)
    ctx = ctx_for()
    emit_text_to_columns(tool, {"Input": "src"}, ctx)
    assert any("ErrorHandling is 'Drop'" in i.message for i in ctx.issues)


def test_text_to_columns_no_num_fields_is_flagged_not_guessed():
    tool = tool_with_config("TextToColumns", """
        <Configuration>
          <Field>Field_1</Field>
          <RootName>Col</RootName>
          <Delimeters value=","/>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_text_to_columns(tool, {"Input": "src"}, ctx)[0][1]
    assert "SELECT * FROM src" in body
    assert any("Split to Rows" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# DateTime
# ----------------------------------------------------------------------
def test_datetime_string_to_date_uses_verified_real_format():
    # Real downloaded workflow: '16-JUN-01' with format 'dd-Mon-yy' -> 2001-06-16.
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="False"/>
          <InputFieldName>Col3</InputFieldName>
          <Format>dd-Mon-yy</Format>
          <OutputFieldName>Poem_Read_Date</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "TO_DATE(Col3, 'DD-MON-YY') AS Poem_Read_Date" in body


def test_datetime_format_with_time_tokens_uses_to_timestamp():
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="False"/>
          <InputFieldName>Raw</InputFieldName>
          <Format>yyyy-MM-dd HH:mm:ss</Format>
          <OutputFieldName>Parsed</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "TO_TIMESTAMP(Raw, 'YYYY-MM-DD HH24:MI:SS') AS Parsed" in body


def test_datetime_lowercase_mm_is_minutes_not_month():
    # The case-sensitivity trap: Alteryx's lowercase 'mm' is minutes,
    # uppercase 'MM' is month -- both appear in the same mask here.
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="False"/>
          <InputFieldName>Raw</InputFieldName>
          <Format>MM/dd/yyyy HH:mm</Format>
          <OutputFieldName>Parsed</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "'MM/DD/YYYY HH24:MI'" in body


def test_datetime_is_from_true_converts_date_to_string():
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="True"/>
          <InputFieldName>OrderDate</InputFieldName>
          <Format>yyyy-MM-dd</Format>
          <OutputFieldName>OrderDateText</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "TO_CHAR(OrderDate, 'YYYY-MM-DD') AS OrderDateText" in body
