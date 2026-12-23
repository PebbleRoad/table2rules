"""Contract tests for the public ``table2rules`` API surface.

These guard the semver contract: shape of ``RenderReport`` / ``TableReport``,
``render_mode`` values, ``REASONS`` catalogue, ``LogicRule`` immutability,
``strict`` behaviour, and the ``TableTooLargeError`` path. Anything touching
these fields becomes a visible test failure instead of a silent downstream
break.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from table2rules import (
    REASONS,
    REASONS_BY_SEVERITY,
    RENDER_MODE_FLAT,
    RENDER_MODE_PASSTHROUGH,
    RENDER_MODE_RULES,
    RENDER_MODE_SKIPPED,
    LogicRule,
    RenderReport,
    Table2RulesError,
    TableTooLargeError,
    process_table,
    process_tables_to_text,
    process_tables_with_stats,
)

ROOT = Path(__file__).resolve().parent.parent


# --- LogicRule --------------------------------------------------------------


def test_logicrule_is_frozen() -> None:
    rule = LogicRule(outcome="x", position=(0, 0))
    with pytest.raises(Exception):  # FrozenInstanceError on 3.11+
        rule.outcome = "y"  # type: ignore[misc]


def test_logicrule_is_hashable() -> None:
    rule = LogicRule(outcome="x", position=(0, 0), row_headers=("A",), col_headers=("B",))
    # Usable as a dict key / set member — tuple-valued headers make this sound.
    assert {rule: 1}[rule] == 1
    assert rule in {rule}


def test_logicrule_no_conditions_field() -> None:
    # Removed in 0.2.0 — ensure it stays gone.
    rule = LogicRule(outcome="x", position=(0, 0))
    assert not hasattr(rule, "conditions")


# --- Exceptions -------------------------------------------------------------


def test_tabletoolarge_is_table2rules_error() -> None:
    assert issubclass(TableTooLargeError, Table2RulesError)
    assert issubclass(Table2RulesError, Exception)


# --- Empty / trivial inputs -------------------------------------------------


def test_empty_html_returns_empty_report() -> None:
    text, report = process_tables_with_stats("")
    assert text == ""
    assert report.tables == ()
    assert report.tables_rendered == 0
    assert report.tables_flagged == 0


def test_html_without_tables_returns_empty_report() -> None:
    text, report = process_tables_with_stats("<p>no tables here</p>")
    assert text == ""
    assert report.tables == ()


# --- Clean render (render_mode="rules") -------------------------------------


CLEAN_TABLE = (
    "<table>"
    "<thead><tr><th>Metric</th><th>Q1</th><th>Q2</th></tr></thead>"
    "<tbody>"
    "<tr><th>Revenue</th><td>100</td><td>120</td></tr>"
    "<tr><th>Cost</th><td>50</td><td>60</td></tr>"
    "</tbody></table>"
)


def _span_bomb() -> str:
    """A small HTML string that expands to a grid past the 1M-cell cap.

    Two cells per row at ``colspan=600`` each → ``max_cols = 1200`` after
    per-cell clamping (both fit under the 1000 per-cell cap). 900 rows →
    ``1200 * 900 = 1_080_000`` cells, past ``MAX_GRID_CELLS = 1_000_000``.

    Keeps the source HTML ~25 KB so BeautifulSoup isn't the bottleneck — the
    interesting behaviour is ``parse_table_to_grid`` refusing to allocate.
    """
    row = '<tr><td colspan="600">a</td><td colspan="600">b</td></tr>'
    return "<table>" + row * 900 + "</table>"


SPAN_BOMB = _span_bomb()


def _pre_repair_span_bomb() -> str:
    """Oversized after per-cell clamping, before parser grid allocation.

    This exercises the repair-time logical grid used by header detection. The
    parser has its own cap, but repair must refuse the same shape before it
    expands span-derived occupancy structures.
    """
    row = '<tr><td colspan="2000">a</td><td colspan="2000">b</td></tr>'
    return "<table>" + row * 501 + "</table>"


PRE_REPAIR_SPAN_BOMB = _pre_repair_span_bomb()


def test_clean_table_produces_rules_mode() -> None:
    text, report = process_tables_with_stats(CLEAN_TABLE)
    assert text  # non-empty
    assert len(report.tables) == 1
    tr = report.tables[0]
    assert tr.table_index == 0
    assert tr.render_mode == "rules"
    assert tr.gate_ok is True
    assert tr.reasons == ()
    assert tr.error is None
    assert report.tables_rendered == 1
    assert report.tables_flagged == 0


def test_string_api_matches_stats_api_text() -> None:
    # The text output must not depend on which entry point you call.
    text_only = process_tables_to_text(CLEAN_TABLE)
    text_stats, _ = process_tables_with_stats(CLEAN_TABLE)
    assert text_only == text_stats


# --- Fallback render modes --------------------------------------------------


def test_span_bomb_is_skipped_with_input_too_large() -> None:
    text, report = process_tables_with_stats(SPAN_BOMB)
    assert text == ""
    assert len(report.tables) == 1
    tr = report.tables[0]
    assert tr.render_mode == "skipped"
    assert "input_too_large" in tr.reasons
    assert tr.error is not None  # carries the message


def test_pre_repair_span_bomb_is_skipped_with_input_too_large() -> None:
    text, report = process_tables_with_stats(PRE_REPAIR_SPAN_BOMB)
    assert text == ""
    assert len(report.tables) == 1
    tr = report.tables[0]
    assert tr.render_mode == "skipped"
    assert tr.reasons == ("input_too_large",)
    assert tr.error is not None


def test_malformed_span_values_are_bounded_without_processing_error() -> None:
    html = '<table><tr><td colspan="bogus">Title</td></tr><tr><td>A</td><td>B</td></tr></table>'
    text, report = process_tables_with_stats(html)
    # The bogus colspan is clamped to 1; the headless leading stub column then
    # reads "A" as the row label. "Title" stays a peer label line (headless
    # promotion never claims hierarchy), so both rows survive in order.
    assert text == "Title\nA: B"
    assert len(report.tables) == 1
    tr = report.tables[0]
    assert tr.render_mode == "rules"
    assert "processing_error" not in tr.reasons
    assert tr.error is None


def test_overlapping_spans_fail_open_to_flat_rows() -> None:
    html = (
        "<table>"
        "<thead><tr><th>Row</th><th>A</th><th>B</th><th>C</th></tr></thead>"
        "<tbody>"
        "<tr><th>r1</th><td>a</td><td rowspan='2'>carry</td><td>c</td></tr>"
        "<tr><th>r2</th><td colspan='3'>wide</td></tr>"
        "</tbody></table>"
    )
    text, report = process_tables_with_stats(html)
    assert text == "Row | A | B | C\nr1 | a | carry | c\nr2 | wide"
    assert len(report.tables) == 1
    tr = report.tables[0]
    assert tr.render_mode == "flat"
    assert "high_duplicate_positions" in tr.reasons
    assert "high_position_conflict" in tr.reasons


def test_strict_mode_raises_too_large() -> None:
    with pytest.raises(TableTooLargeError):
        process_tables_with_stats(SPAN_BOMB, strict=True)


def test_strict_mode_raises_pre_repair_too_large() -> None:
    with pytest.raises(TableTooLargeError):
        process_tables_with_stats(PRE_REPAIR_SPAN_BOMB, strict=True)


def test_multiple_tables_indexed_and_ordered() -> None:
    html = CLEAN_TABLE + "<table><tr><td>lone</td></tr></table>"
    _, report = process_tables_with_stats(html)
    assert [t.table_index for t in report.tables] == [0, 1]
    assert report.tables[0].render_mode == "rules"
    # Second is a 1x1 table with no header context — degrades.
    assert report.tables[1].render_mode in ("flat", "passthrough")


# --- Per-table provenance: caption + text -----------------------------------


def test_tablereport_text_matches_concatenated_output_for_single_table() -> None:
    text, report = process_tables_with_stats(CLEAN_TABLE)
    assert len(report.tables) == 1
    assert report.tables[0].text == text


def test_tablereport_text_partitions_concatenated_output_across_tables() -> None:
    # Two distinct tables — each report's ``text`` must hold exactly the
    # lines that table contributed, and re-joining them must reproduce the
    # flat output. This is the contract callers rely on for provenance.
    html = CLEAN_TABLE + "<table><tr><td>lone</td></tr></table>"
    text, report = process_tables_with_stats(html)
    assert len(report.tables) == 2
    rejoined = "\n".join(t.text for t in report.tables if t.text)
    assert rejoined == text
    # First table's lines are not present in the second's text, and vice versa.
    assert "Revenue" in report.tables[0].text
    assert "Revenue" not in report.tables[1].text


def test_tablereport_caption_extracted_from_caption_element() -> None:
    html = (
        "<table>"
        "<caption>Quarterly Revenue</caption>"
        "<thead><tr><th>Metric</th><th>Q1</th></tr></thead>"
        "<tbody><tr><th>Revenue</th><td>100</td></tr></tbody>"
        "</table>"
    )
    _, report = process_tables_with_stats(html)
    assert report.tables[0].caption == "Quarterly Revenue"


def test_tablereport_caption_is_none_when_absent() -> None:
    _, report = process_tables_with_stats(CLEAN_TABLE)
    assert report.tables[0].caption is None


def test_tablereport_caption_ignores_html_id_attribute() -> None:
    # ``id`` is intentionally not used as a table name — only ``<caption>``.
    html = (
        '<table id="quarterly-revenue">'
        "<thead><tr><th>Metric</th><th>Q1</th></tr></thead>"
        "<tbody><tr><th>Revenue</th><td>100</td></tr></tbody>"
        "</table>"
    )
    _, report = process_tables_with_stats(html)
    assert report.tables[0].caption is None


def test_tablereport_caption_does_not_leak_from_nested_table() -> None:
    # A caption inside a nested table must not be attributed to the outer
    # table — ``find("caption", recursive=False)`` enforces direct-child only.
    html = (
        "<table>"
        "<thead><tr><th>Outer</th><th>Col</th></tr></thead>"
        "<tbody><tr><th>row</th><td>"
        "<table><caption>Inner Caption</caption>"
        "<tr><td>x</td></tr></table>"
        "</td></tr></tbody>"
        "</table>"
    )
    _, report = process_tables_with_stats(html)
    # Only one top-level table is reported (nested tables are folded in).
    assert len(report.tables) == 1
    assert report.tables[0].caption is None


def test_tablereport_text_empty_for_skipped_tables() -> None:
    _, report = process_tables_with_stats(SPAN_BOMB)
    assert report.tables[0].render_mode == "skipped"
    assert report.tables[0].text == ""


def test_tablereport_default_field_values_back_compat() -> None:
    # Constructing a TableReport without the new fields must still work,
    # so existing callers (and pickled records) keep deserialising.
    from table2rules.report import TableReport

    tr = TableReport(
        table_index=0,
        render_mode="rules",
        gate_ok=True,
        gate_score=1.0,
        reasons=(),
    )
    assert tr.caption is None
    assert tr.text == ""


# --- process_table (single-table API) ---------------------------------------


def test_process_table_fail_open_returns_empty_list() -> None:
    # Malformed input that raises inside the pipeline — fail-open default.
    assert process_table("<table><tr><td>x</td></tr></table>") == [] or process_table(
        "<table><tr><td>x</td></tr></table>"
    )  # may or may not pass gate; just must not raise
    # Truly broken input still doesn't raise:
    assert process_table("not html at all") == []


def test_process_table_strict_raises_on_span_bomb() -> None:
    with pytest.raises(TableTooLargeError):
        process_table(SPAN_BOMB, strict=True)


# --- REASONS catalogue ------------------------------------------------------


def test_reasons_catalogue_shape() -> None:
    assert isinstance(REASONS, dict)
    assert REASONS  # non-empty
    for key, description in REASONS.items():
        assert isinstance(key, str) and key
        assert isinstance(description, str) and description
    # Report-level reasons that this test file reaches must be documented.
    for required in (
        "input_too_large",
        "processing_error",
        "low_coverage",
        "low_header_attachment",
        "no_candidate_data_cells",
    ):
        assert required in REASONS, f"{required} missing from REASONS catalogue"


def test_every_reason_emitted_by_corpus_is_documented() -> None:
    """Fuzz the full fixture corpus; assert every emitted reason is in REASONS.

    This is the semver check: if the gate ever adds a new reason string, this
    test fails until the author also updates REASONS with a description.
    """
    fixtures = [
        p
        for p in (ROOT / "tests").rglob("*.md")
        if "realworld" not in p.parts and p.parent != ROOT / "tests"
    ]
    seen: set[str] = set()
    for p in fixtures:
        _, report = process_tables_with_stats(p.read_text(encoding="utf-8"))
        for t in report.tables:
            seen.update(t.reasons)
    undocumented = seen - set(REASONS)
    assert not undocumented, (
        f"emitted reasons missing from REASONS catalogue: {sorted(undocumented)}"
    )


# --- RenderReport.merge -----------------------------------------------------


def test_merge_concatenates_tables_preserving_indices() -> None:
    _, r1 = process_tables_with_stats(CLEAN_TABLE)
    _, r2 = process_tables_with_stats(CLEAN_TABLE + CLEAN_TABLE)
    merged = RenderReport.merge([r1, r2])
    assert len(merged.tables) == 3
    # Original indices are preserved, not renumbered.
    assert [t.table_index for t in merged.tables] == [0, 0, 1]
    assert merged.tables_rendered == 3
    assert merged.tables_flagged == 0


def test_merge_empty_iterable_returns_empty_report() -> None:
    merged = RenderReport.merge([])
    assert merged.tables == ()
    assert merged.tables_rendered == 0


# --- TableReport shape ------------------------------------------------------


def test_tablereport_is_frozen() -> None:
    _, report = process_tables_with_stats(CLEAN_TABLE)
    tr = report.tables[0]
    with pytest.raises(Exception):
        tr.render_mode = "flat"  # type: ignore[misc]


def test_tablereport_render_mode_values_are_from_literal_set() -> None:
    # Exhaustive list — any new value requires documentation here and a
    # matching minor-version bump of the library.
    allowed = {"rules", "flat", "passthrough", "skipped"}
    _, report = process_tables_with_stats(CLEAN_TABLE + "<table><tr><td>lone</td></tr></table>")
    for t in report.tables:
        assert t.render_mode in allowed


# --- Render-mode constants --------------------------------------------------


def test_render_mode_constants_match_literal_values() -> None:
    # Constants must equal the string literals so
    # ``t.render_mode == RENDER_MODE_RULES`` behaves the same as
    # ``t.render_mode == "rules"``.
    assert RENDER_MODE_RULES == "rules"
    assert RENDER_MODE_FLAT == "flat"
    assert RENDER_MODE_PASSTHROUGH == "passthrough"
    assert RENDER_MODE_SKIPPED == "skipped"

    # And they must cover every value in the Literal type.
    assert {
        RENDER_MODE_RULES,
        RENDER_MODE_FLAT,
        RENDER_MODE_PASSTHROUGH,
        RENDER_MODE_SKIPPED,
    } == {"rules", "flat", "passthrough", "skipped"}


# --- REASONS_BY_SEVERITY grouping ------------------------------------------


def test_reasons_by_severity_partitions_catalogue() -> None:
    """Every REASONS key appears in exactly one severity bucket, no more."""
    grouped: set[str] = set()
    for bucket, codes in REASONS_BY_SEVERITY.items():
        assert isinstance(codes, frozenset), f"{bucket} bucket must be frozen"
        overlap = grouped & codes
        assert not overlap, f"codes {overlap} appear in multiple buckets"
        grouped.update(codes)

    missing_from_buckets = set(REASONS) - grouped
    assert not missing_from_buckets, (
        f"codes in REASONS but not in REASONS_BY_SEVERITY: {sorted(missing_from_buckets)}"
    )

    missing_from_catalogue = grouped - set(REASONS)
    assert not missing_from_catalogue, (
        f"codes in REASONS_BY_SEVERITY but not in REASONS: {sorted(missing_from_catalogue)}"
    )


def test_reasons_by_severity_has_expected_buckets() -> None:
    # Renaming a bucket is a breaking change — guard it.
    assert set(REASONS_BY_SEVERITY) == {"defensive", "confidence", "input"}


# --- Cell text extraction: inline <style> / <script> noise -----------------


def test_inline_style_tag_excluded_from_cell_text() -> None:
    """Inline <style> blocks injected by Wikipedia templates must not appear
    in emitted rule values. Regression for the CSS-noise silent failure."""
    html = """
    <table>
      <thead>
        <tr><th>District</th><th>Talukas</th></tr>
      </thead>
      <tbody>
        <tr>
          <th scope="row">Bagalkot</th>
          <td><style>.div-col{column-width:30em}</style>Badami Bagalkot Bilagi</td>
        </tr>
      </tbody>
    </table>
    """
    text, report = process_tables_with_stats(html, strict=False)

    assert report.tables[0].render_mode == "rules"
    assert ".div-col" not in text
    assert "column-width" not in text
    assert "Badami" in text


def test_inline_script_tag_excluded_from_cell_text() -> None:
    """Inline <script> blocks must not bleed into emitted rule values."""
    html = """
    <table>
      <thead>
        <tr><th>Region</th><th>Population</th></tr>
      </thead>
      <tbody>
        <tr>
          <th scope="row">South</th>
          <td><script>var x=1;</script>4,200,000</td>
        </tr>
      </tbody>
    </table>
    """
    text, report = process_tables_with_stats(html, strict=False)

    assert report.tables[0].render_mode == "rules"
    assert "var x" not in text
    assert "4,200,000" in text


def _headless(*rows: tuple) -> str:
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table>{body}</table>"


@pytest.mark.parametrize(
    "rows",
    [
        # fuller than the totals rows below it, so it was promoted to header
        [("1", "BABY POTATO", "50,500"), ("1", "TUNA", "67,000"), ("Total", "", "117,500")],
        # one figure among three headings
        [("ICED", "TT", "20,000"), ("ICED", "GT", "22,000"), ("CASH", "42,000", "")],
        # the amount sits inside the text
        [("SOUP 1 43.636", "43,636", "A"), ("TEA 1 3.000", "3,000", ""), ("DUE", "46,636", "A")],
    ],
)
def test_a_line_item_is_not_guessed_as_the_header(rows: list) -> None:
    text, report = process_tables_with_stats(_headless(*rows), format="rules")
    assert report.tables[0].render_mode == RENDER_MODE_FLAT
    assert " | ".join(rows[0]) in text and " | ".join(rows[1]).rstrip() in text


def test_an_item_name_on_its_own_line_is_not_a_header() -> None:
    html = (
        '<table><tr><td colspan="2">ICED TEA</td><td></td></tr>'
        "<tr><td>1</td><td>@20.000</td><td>20.000</td></tr>"
        '<tr><td colspan="2">HOT TEA</td><td></td></tr>'
        "<tr><td>1</td><td>@15.000</td><td>15.000</td></tr></table>"
    )
    assert "ICED TEA:" not in process_tables_with_stats(html, format="rules")[0]


def test_guessed_and_marked_headers_that_are_labels_stay() -> None:
    years = _headless(("", "2025", "2024"), ("Income", "1,082", "937"), ("Tax", "82", "37"))
    text, report = process_tables_with_stats(years, format="rules")
    assert report.tables[0].render_mode == RENDER_MODE_RULES and "Income | 2025: 1,082" in text
    marked = (
        "<table><thead><tr><th>Item</th><th>10,000</th><th>20,000</th></tr></thead>"
        "<tr><td>Fee</td><td>5</td><td>9</td></tr></table>"
    )
    assert process_tables_with_stats(marked, format="rules")[1].tables[0].gate_ok
