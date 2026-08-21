"""Tests for the Snowpark output target.

Mirrors test_alteryx_migrate.py's structure: expression-translation traps first
(these are where a naive translation runs cleanly and returns a wrong
answer), then emitter-level checks.
"""

from pathlib import Path
import sys

from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alteryx_migrate.emitters import EmitContext
from alteryx_migrate.parser import Tool, Workflow
from alteryx_migrate.snowpark import (
    SnowparkExpressionTranslator,
    emit_cross_tab,
    emit_dynamic_rename,
    emit_filter,
    emit_join,
    emit_datetime,
    emit_generate_rows,
    emit_multi_field_formula,
    emit_multi_row_formula,
    emit_output,
    emit_rank,
    emit_regex,
    emit_running_total,
    emit_select,
    emit_summarize,
    emit_text_to_columns,
    emit_tile,
    emit_transpose,
    emit_unique,
)

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "sales_rollup.yxmd"


def tx(expression: str):
    return SnowparkExpressionTranslator().translate(expression)


def ctx_for():
    return EmitContext(workflow=Workflow(name="t", path=SAMPLE), translator=SnowparkExpressionTranslator())


def tool_with_config(kind: str, xml: str, tool_id: str = "1", cached_output_schema=None, cached_output_source=None) -> Tool:
    return Tool(
        tool_id=tool_id, plugin="", kind=kind, config=etree.fromstring(xml),
        cached_output_schema=cached_output_schema, cached_output_source=cached_output_source,
    )


# ----------------------------------------------------------------------
# expression translation — the precedence-critical traps
# ----------------------------------------------------------------------
def test_field_becomes_col_call():
    assert tx("[Amount]").code == "col('Amount')"


def test_double_quoted_string_becomes_single_quoted():
    assert tx('[Status] = "Active"').code == "col('Status') == 'Active'"


def test_bare_equals_becomes_python_double_equals():
    # Alteryx's '=' is equality (like SQL); Python's bare '=' is assignment.
    assert "==" in tx('[Status] = "Active"').code
    assert tx('[Status] = "Active"').code.count("=") == 2  # only the == pair, no bare =


def test_pipe_pipe_wraps_both_sides_in_parens():
    # Python's | binds TIGHTER than comparisons — without explicit parens,
    # `a > 1 | b > 2` parses as `a > (1 | b) > 2`. This is the single
    # highest-value assertion in this file.
    assert tx("[A] > 1 || [B] > 2").code == "(col('A') > 1) | (col('B') > 2)"


def test_double_ampersand_wraps_both_sides_in_parens():
    assert tx("[A] > 1 && [B] > 2").code == "(col('A') > 1) & (col('B') > 2)"


def test_mixed_or_and_nests_correctly():
    got = tx('[A] > 1 || [B] > 2 && [C] = "x"').code
    assert got == "(col('A') > 1) | ((col('B') > 2) & (col('C') == 'x'))"


def test_word_form_and_or_not_also_get_wrapped():
    # Alteryx accepts AND/OR/NOT as well as &&/||/! — same precedence trap.
    assert tx("[A] > 1 AND [B] > 2").code == "(col('A') > 1) & (col('B') > 2)"


def test_keyword_in_string_literal_is_not_corrupted():
    # The word-form AND/OR/NOT normalisation must skip string literals, or
    # data containing "and"/"or" as text gets silently mangled — the same
    # class of bug fixed in the SQL translator's _apply_keywords.
    assert tx('[Category] = "Food and Beverage"').code == "col('Category') == 'Food and Beverage'"


def test_iif_becomes_f_iff():
    assert tx('IIF([A] > 1, "big", "small")').code == "F.iff(col('A') > 1, 'big', 'small')"


def test_if_then_else_endif_becomes_when_otherwise():
    got = tx('IF [A] > 1 THEN "big" ELSE "small" ENDIF').code
    assert got == "F.when(col('A') > 1, 'big').otherwise('small')"


def test_if_elseif_chain():
    got = tx('IF [A] > 2 THEN "hi" ELSEIF [A] > 1 THEN "mid" ELSE "lo" ENDIF').code
    assert got == "F.when(col('A') > 2, 'hi').when(col('A') > 1, 'mid').otherwise('lo')"


def test_if_without_else_has_no_otherwise_call():
    # No ELSE means Alteryx returns NULL when no branch matches — Snowpark's
    # .when() chain already defaults to NULL without .otherwise(), so this
    # must NOT synthesize a fake otherwise() call.
    got = tx('IF [A] = 1 THEN "one" ENDIF').code
    assert got == "F.when(col('A') == 1, 'one')"
    assert "otherwise" not in got


def test_nested_if_inside_a_then_branch():
    got = tx('IF [A] = 1 THEN IF [B] = 1 THEN "both" ELSE "a only" ENDIF ELSE "neither" ENDIF').code
    assert got == "F.when(col('A') == 1, F.when(col('B') == 1, 'both').otherwise('a only')).otherwise('neither')"


def test_substring_reindexed_from_zero_to_one():
    assert tx("Substring([Name], 0, 3)").code == "F.substring(col('Name'), 1, 3)"


def test_left_and_right_map_to_substring():
    assert tx("Left([Name], 3)").code == "F.substring(col('Name'), 1, 3)"
    assert tx("Right([Name], 3)").code == "F.substring(col('Name'), -(3))"


def test_datetimediff_argument_order_is_reversed():
    got = tx('DateTimeDiff([Ship], [Order], "days")').code
    assert got == "F.datediff('days', col('Order'), col('Ship'))"


def test_unary_not_becomes_tilde_with_warning():
    result = tx("!IsNull([X])")
    assert result.code == "~col('X').is_null()"
    assert any("~" in w for w in result.warnings)


# ----------------------------------------------------------------------
# emitters
# ----------------------------------------------------------------------
def test_select_produces_explicit_projection():
    tool = tool_with_config("Select", '<Configuration><SelectFields><SelectField field="ID"/><SelectField field="Amount" rename="Amt"/></SelectFields></Configuration>')
    body = emit_select(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'col("ID")' in body
    assert 'col("Amount").alias("Amt")' in body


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
    assert "col('') ==" not in body
    assert "col('Distance') < 400000" in body


def test_join_prefixes_colliding_right_columns_when_schema_known():
    tool = tool_with_config("Join", """
        <Configuration>
          <JoinInfo connection="Left"><Field field="ID"/></JoinInfo>
          <JoinInfo connection="Right"><Field field="ID"/></JoinInfo>
        </Configuration>
    """)
    ctx = ctx_for()
    ctx.known_schema["left_src"] = ["ID", "Status"]
    ctx.known_schema["right_src"] = ["ID", "Status", "Region"]
    join_body = emit_join(tool, {"Left": "left_src", "Right": "right_src"}, ctx)[0][1]
    assert '.alias("Right_Status")' in join_body
    assert 'right_src.col("Region")' in join_body


def test_summarize_groups_and_aggregates():
    tool = tool_with_config("Summarize", """
        <Configuration><SummarizeFields>
          <SummarizeField field="Region" action="GroupBy" rename="Region"/>
          <SummarizeField field="Amount" action="Sum" rename="Total"/>
        </SummarizeFields></Configuration>
    """)
    body = emit_summarize(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'group_by(col("Region"))' in body
    assert 'F.sum(col("Amount")).alias("Total")' in body


def test_unique_drops_duplicates_with_key():
    tool = tool_with_config("Unique", '<Configuration><Field field="CustomerID"/></Configuration>')
    ctes = emit_unique(tool, {"Input": "src"}, ctx_for())
    bodies = "\n".join(body for _, body in ctes)
    assert "Window.partition_by" in bodies
    assert 'filter(col("_rn") == 1)' in bodies


def test_running_total_uses_window_sum():
    tool = tool_with_config("RunningTotal", """
        <Configuration>
          <GroupByFields><Field field="Region"/></GroupByFields>
          <RunningTotalFields><Field field="Amount"/></RunningTotalFields>
        </Configuration>
    """)
    body = emit_running_total(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "Window.partition_by(col(\"Region\"))" in body
    assert 'F.sum(col("Amount")).over(' in body


def test_rank_uses_window_row_number():
    tool = tool_with_config("Rank", """
        <Configuration>
          <RankingModes><Mode value="Dense"/></RankingModes>
          <SortInfo><Field field="Score" order="Descending"/></SortInfo>
        </Configuration>
    """)
    body = emit_rank(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "F.dense_rank().over(" in body
    assert 'col("Score").desc()' in body


def test_tile_uses_window_ntile():
    tool = tool_with_config("Tile", """
        <Configuration>
          <Method>EqualRecords</Method>
          <EqualRecords><NumTiles value="4"/><EqualRecordsSortField>Spend</EqualRecordsSortField></EqualRecords>
        </Configuration>
    """)
    body = emit_tile(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "F.ntile(F.lit(4)).over(" in body
    assert 'col("Spend")' in body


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
    body = emit_transpose(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.lit("Jan").alias("Name")' in body
    assert 'col("Jan").alias("Value")' in body
    assert "union_all_by_name" in body
    assert "Skip" not in body


# ----------------------------------------------------------------------
# Real-file regressions — each of these came from an actual downloaded
# workflow, not a constructed example.
# ----------------------------------------------------------------------
def test_redundant_outer_parens_around_if_condition_still_gets_wrapped():
    # "IF ([A] > 0 && [A] < 10) THEN ... " — the user's own wrapping parens
    # put && at paren-depth 1, invisible to a naive top-level scan, which
    # left raw "&&" in the output (a SyntaxError) before the fix.
    got = tx('IF ([A] > 0 && [A] < 10) THEN "mid" ELSE "out" ENDIF').code
    assert "&&" not in got
    assert got == "F.when((col('A') > 0) & (col('A') < 10), 'mid').otherwise('out')"


def test_leading_zero_operand_is_quoted_as_string():
    # A Filter Simple-mode Operand of "095" (a zero-padded code) embedded
    # bare is a hard SyntaxError in Python ("095" isn't a valid int
    # literal) and a silent type-mismatch risk in SQL.
    tool = tool_with_config("Filter", """
        <Configuration>
          <Mode>Simple</Mode>
          <Simple>
            <Operator>=</Operator>
            <Field>County</Field>
            <Operands><Operand>095</Operand></Operands>
          </Simple>
        </Configuration>
    """)
    body = emit_filter(tool, {"Input": "src"}, ctx_for())[0][1]
    assert "== 095" not in body
    assert "== '095'" in body


def test_output_escapes_backslashes_in_destination():
    # A Windows file-path annotation used as the write destination (no
    # explicit File config) embeds raw backslashes — "\U..." parses as a
    # (broken) unicode escape in a plain Python string.
    tool = tool_with_config("Output", "<Configuration/>", tool_id="9")
    tool.annotation = r"C:\Users\name\output_file.csv"
    body = emit_output(tool, {"Input": "src"}, ctx_for())[0][1]
    import ast
    ast.parse(body)


def test_in_operator_on_a_field_uses_isin():
    got = tx('[Status] IN ("A", "B")').code
    assert got == "col('Status').isin('A', 'B')"


def test_in_operator_on_a_literal_uses_native_python_in():
    # A plain value (not a Column) can't call .isin() — Column's __eq__
    # returns another Column, not a bool, so Python's native `in` doesn't
    # work on a Column either; the two cases need genuinely different code.
    got = tx('"January" IN ("January", "February", "March")').code
    assert got == "('January' in ('January', 'February', 'March'))"
    import ast
    ast.parse(got)


def test_in_operator_single_item_gets_trailing_comma():
    # Without the trailing comma, ("x") is just parenthesized "x" (a
    # string), not a tuple — "y" in "x" becomes a substring check, not
    # membership.
    got = tx('"a" IN ("a")').code
    assert got == "('a' in ('a',))"


def test_multi_row_formula_emits_lag():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>RunningTotal</CreateField_Name>
          <Expression>[Row-1:RunningTotal] + [Amount]</Expression>
        </Configuration>
    """)
    body = emit_multi_row_formula(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.lag(col("RunningTotal"), 1).over(Window.order_by(F.lit(1)))' in body
    assert 'with_column("RunningTotal",' in body


def test_multi_row_formula_emits_lead_for_positive_offset():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Next</CreateField_Name>
          <Expression>[Row+1:Value]</Expression>
        </Configuration>
    """)
    body = emit_multi_row_formula(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.lead(col("Value"), 1).over(Window.order_by(F.lit(1)))' in body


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
    assert '.partition_by(col("CustomerID")).order_by(F.lit(1))' in body


def test_multi_row_formula_flags_non_empty_other_rows():
    tool = tool_with_config("MultiRowFormula", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Prev</CreateField_Name>
          <Expression>[Row-1:Value]</Expression>
          <OtherRows>Nearest</OtherRows>
        </Configuration>
    """)
    ctx = ctx_for()
    emit_multi_row_formula(tool, {"Input": "src"}, ctx)
    assert any("OtherRows is set to 'Nearest'" in i.message for i in ctx.issues)


def test_multi_row_formula_outside_multi_row_context_flags_and_placeholders():
    # A bare [Row-1:Field] reference translated without multi_row context
    # (e.g. by a different tool type that shouldn't have this syntax at
    # all) must not crash or silently emit garbage.
    result = SnowparkExpressionTranslator().translate("[Row-1:Value]")
    assert "TODO multi-row" in result.code
    assert any("no Snowpark equivalent" in w for w in result.warnings)


def test_generate_rows_builds_temp_view_and_recursive_sql():
    tool = tool_with_config("GenerateRows", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Counter</CreateField_Name>
          <Expression_Init>1</Expression_Init>
          <Expression_Cond>Counter &lt; 10</Expression_Cond>
          <Expression_Loop>Counter + 1</Expression_Loop>
        </Configuration>
    """, tool_id="7")
    lines = emit_generate_rows(tool, {"Input": "src"}, ctx_for())
    view_line = lines[0][1]
    sql_line = lines[1][1]
    assert view_line == 'src.create_or_replace_temp_view("__gen_rows_input_7")'
    assert "WITH RECURSIVE gen_rows_7 AS (" in sql_line
    assert "__gen_rows_input_7" in sql_line
    assert "UNION ALL" in sql_line
    assert "EXCLUDE (Counter)" in sql_line
    assert 'session.sql("""' in sql_line


def test_generate_rows_flags_no_dataframe_equivalent():
    tool = tool_with_config("GenerateRows", """
        <Configuration>
          <UpdateField value="False"/>
          <CreateField_Name>Counter</CreateField_Name>
          <Expression_Init>1</Expression_Init>
          <Expression_Cond>Counter &lt; 10</Expression_Cond>
          <Expression_Loop>Counter + 1</Expression_Loop>
        </Configuration>
    """)
    ctx = ctx_for()
    emit_generate_rows(tool, {"Input": "src"}, ctx)
    assert any("no native Snowpark DataFrame equivalent" in i.message for i in ctx.issues)


def test_multi_field_formula_applies_per_field():
    tool = tool_with_config("MultiFieldFormula", """
        <Configuration>
          <Fields><Field name="Jan"/><Field name="Feb"/></Fields>
          <CopyOutput value="False"/>
          <Expression>[_CurrentField_] * 2</Expression>
        </Configuration>
    """)
    lines = emit_multi_field_formula(tool, {"Input": "src"}, ctx_for())
    bodies = "\n".join(body for _, body in lines)
    assert 'with_column("Jan", col(\'Jan\') * 2)' in bodies
    assert 'with_column("Feb", col(\'Feb\') * 2)' in bodies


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
    assert 'with_column("Jan_pct"' in body


# ----------------------------------------------------------------------
# RegEx
# ----------------------------------------------------------------------
def test_regex_match_uses_rlike():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(\\d+)"/>
          <CaseInsensitve value="True"/>
          <Method>Match</Method>
          <Match><Field>Name_Matched</Field></Match>
        </Configuration>
    """)
    body = emit_regex(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'col("Name").rlike("(?i)(\\\\d+)")' in body
    assert 'with_column("Name_Matched"' in body


def test_regex_backreference_is_escaped_for_python():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(.)\\1"/>
          <Method>Match</Method>
          <Match><Field>Dup</Field></Match>
        </Configuration>
    """)
    body = emit_regex(tool, {"Input": "src"}, ctx_for())[0][1]
    import ast
    ast.parse(body)
    assert "\\\\1" in body


def test_regex_replace_overwrites_in_place():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="x"/>
          <Method>Replace</Method>
          <Replace expression="y"/>
        </Configuration>
    """)
    body = emit_regex(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'with_column("Name", F.regexp_replace(col("Name"), "x", "y"))' in body


def test_regex_parse_complex_extracts_named_groups():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(\\d+)-(\\d+)"/>
          <Method>ParseComplex</Method>
          <ParseComplex><Field field="Out1"/><Field field="Out2"/></ParseComplex>
        </Configuration>
    """)
    lines = emit_regex(tool, {"Input": "src"}, ctx_for())
    bodies = "\n".join(body for _, body in lines)
    assert 'F.regexp_extract(col("Name"), "(\\\\d+)-(\\\\d+)", 1)' in bodies
    assert 'F.regexp_extract(col("Name"), "(\\\\d+)-(\\\\d+)", 2)' in bodies
    assert 'with_column("Out1"' in bodies and 'with_column("Out2"' in bodies


def test_regex_split_to_rows_is_flagged_not_faked():
    tool = tool_with_config("RegEx", """
        <Configuration>
          <Field>Name</Field>
          <RegExExpression value="(\\d+)"/>
          <Method>ParseSimple</Method>
          <ParseSimple><SplitToRows value="True"/></ParseSimple>
        </Configuration>
    """)
    ctx = ctx_for()
    body = emit_regex(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# Filter Simple-mode unary operators — same real-file regression as the
# SQL side (IsNull/IsNotNull carry no right-hand operand).
# ----------------------------------------------------------------------
def test_filter_simple_mode_isnotnull_translates_to_is_null_check():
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
    assert "~col('OriginalName').is_null()" in body
    import ast
    ast.parse(body)


# ----------------------------------------------------------------------
# CrossTab / DynamicRename — same cached-schema mechanism as the SQL side.
# ----------------------------------------------------------------------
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
    body = emit_cross_tab(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'group_by(col("ID"))' in body
    assert 'F.sum(F.when(col("Category") == "food", col("Amount"))).alias("food")' in body
    assert 'F.sum(F.when(col("Category") == "travel", col("Amount"))).alias("travel")' in body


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
    assert 'col("Jan_Sales").alias("Jan Sales")' in body


def test_dynamic_rename_without_cache_is_flagged_not_faked():
    tool = tool_with_config("DynamicRename", "<Configuration/>")
    ctx = ctx_for()
    body = emit_dynamic_rename(tool, {"Input": "src"}, ctx)[0][1]
    assert "TODO" in body
    assert any(i.severity == "blocker" for i in ctx.issues)


# ----------------------------------------------------------------------
# Text To Columns
# ----------------------------------------------------------------------
def _t2c_tool():
    return tool_with_config("TextToColumns", """
        <Configuration>
          <Field>Field_1</Field>
          <ErrorHandling>Last</ErrorHandling>
          <RootName>Col</RootName>
          <Delimeters value=","/>
          <NumFields value="3"/>
          <Flags value="0"/>
        </Configuration>
    """)


def test_text_to_columns_uses_strtok_builtin_for_each_token():
    lines = emit_text_to_columns(_t2c_tool(), {"Input": "src"}, ctx_for())
    bodies = "\n".join(body for _, body in lines)
    assert 'F.builtin("strtok")(col("Field_1"), ",", F.lit(1))' in bodies
    assert 'with_column("Col1"' in bodies
    assert 'F.builtin("strtok")(col("Field_1"), ",", F.lit(2))' in bodies


def test_text_to_columns_last_field_is_remainder_via_regexp_instr():
    lines = emit_text_to_columns(_t2c_tool(), {"Input": "src"}, ctx_for())
    body = lines[-1][1]
    assert 'F.builtin("regexp_instr")' in body
    assert 'F.builtin("substr")' in body
    assert '"Col3"' in body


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
    assert body == "df1_texttocolumns = src"
    assert any("Split to Rows" in i.message for i in ctx.issues)


# ----------------------------------------------------------------------
# DateTime
# ----------------------------------------------------------------------
def test_datetime_string_to_date_matches_sql_target():
    # Same real-file case as the SQL suite: '16-JUN-01' + 'dd-Mon-yy' -> 2001-06-16.
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="False"/>
          <InputFieldName>Col3</InputFieldName>
          <Format>dd-Mon-yy</Format>
          <OutputFieldName>Poem_Read_Date</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.builtin("to_date")(col("Col3"), "DD-MON-YY")' in body
    assert '"Poem_Read_Date"' in body


def test_datetime_time_tokens_use_to_timestamp_builtin():
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="False"/>
          <InputFieldName>Raw</InputFieldName>
          <Format>yyyy-MM-dd HH:mm:ss</Format>
          <OutputFieldName>Parsed</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.builtin("to_timestamp")' in body
    assert '"YYYY-MM-DD HH24:MI:SS"' in body


def test_datetime_is_from_true_uses_to_char_builtin():
    tool = tool_with_config("DateTime", """
        <Configuration>
          <IsFrom value="True"/>
          <InputFieldName>OrderDate</InputFieldName>
          <Format>yyyy-MM-dd</Format>
          <OutputFieldName>OrderDateText</OutputFieldName>
        </Configuration>
    """)
    body = emit_datetime(tool, {"Input": "src"}, ctx_for())[0][1]
    assert 'F.builtin("to_char")(col("OrderDate"), "YYYY-MM-DD")' in body
