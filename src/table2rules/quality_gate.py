from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .models import LogicRule


@dataclass
class GateResult:
    ok: bool
    score: float
    reasons: List[str]


def _candidate_data_positions(grid: List[List[Dict]]) -> List[Tuple[int, int]]:
    positions: List[Tuple[int, int]] = []
    for r, row in enumerate(grid):
        for c, cell in enumerate(row):
            if not cell:
                continue
            if cell.get("type") != "td":
                continue
            if cell.get("is_thead", False) or cell.get("is_header_row", False):
                continue
            if not str(cell.get("text", "")).strip():
                continue
            positions.append((r, c))
    return positions


def check_invariants(grid: List[List[Dict]], rules: List[LogicRule]) -> Tuple[bool, List[str]]:
    reasons: List[str] = []
    if not grid or not grid[0]:
        reasons.append("empty_grid")
        return False, reasons

    rows = len(grid)
    cols = len(grid[0])

    for rule in rules:
        r, c = rule.position
        if not (0 <= r < rows and 0 <= c < cols):
            reasons.append("position_out_of_bounds")
            continue

        cell = grid[r][c]
        if cell.get("type") != "td":
            # Value rules must originate from <td>. Label-preservation rules
            # may anchor on the body-<th> label cell itself — a full-width
            # <th scope="row" colspan> annotation row has no <td> to anchor
            # on, and its text is a label, not data. Explicit/implicit header
            # cells stay forbidden for both kinds via the check below.
            if not rule.is_label:
                reasons.append("non_td_rule_cell")
        if cell.get("is_thead", False) or cell.get("is_header_row", False):
            reasons.append("header_cell_emitted")

        rule_outcome = (rule.outcome or "").strip()
        if not rule_outcome:
            reasons.append("empty_rule_outcome")

        if any(not h.strip() for h in (rule.row_headers + rule.col_headers)):
            reasons.append("empty_header_text")

    return len(reasons) == 0, sorted(set(reasons))


# A cell that ends in an amount: "20,000", "Rp35.000", "9.500,00", "Coffee 4.50",
# "BURGER 60000". Not a bare year, nor a date ("31.12.25").
_ENDS_IN_AMOUNT = re.compile(
    r"(?<![\d.,])(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{2})?|\d+[.,]\d{2}|\d{5,})\s*$"
)


def assess_confidence(
    grid: List[List[Dict]], rules: List[LogicRule], source_headers: Optional[bool] = None
) -> GateResult:
    """
    Conservative fail-open gate:
    - Hard-fail on invariant violations.
    - Soft score combines data coverage and header attachment.

    ``source_headers``: whether the SOURCE marked any header (``<thead>`` or
    ``<th>``). The grid cannot say: repair marks a row it guessed the same way.
    ``None`` reads it off the grid.
    """
    ok, inv_reasons = check_invariants(grid, rules)
    if not ok:
        return GateResult(ok=False, score=0.0, reasons=inv_reasons)

    candidates = _candidate_data_positions(grid)
    if not candidates:
        return GateResult(ok=False, score=0.0, reasons=["no_candidate_data_cells"])

    # Score only value rules. Label-preservation rules (a row's label kept
    # visible when it carries no independent value) have no header relationship
    # by design — they are pass-through, not a parser-confidence signal, so they
    # neither help nor hurt the gate. check_invariants above still validates
    # them (a valid <td> anchor, non-empty outcome).
    rules = [r for r in rules if not r.is_label]

    rule_positions = {rule.position for rule in rules}
    coverage = len(rule_positions) / max(1, len(candidates))

    with_headers = sum(1 for rule in rules if rule.row_headers or rule.col_headers)
    header_ratio = with_headers / max(1, len(rules))

    # Penalize duplicate positions and conflicting outcomes at the same position.
    pos_outcomes: Dict[Tuple[int, int], set] = {}
    for rule in rules:
        pos_outcomes.setdefault(rule.position, set()).add(rule.outcome.strip())
    unique_positions = len(pos_outcomes)
    duplicate_ratio = (len(rules) - unique_positions) / max(1, len(rules))
    conflicting_positions = sum(1 for values in pos_outcomes.values() if len(values) > 1)
    conflict_ratio = conflicting_positions / max(1, unique_positions)

    # Penalize noisy self-echo headers (header identical to value)
    self_echo = 0
    for rule in rules:
        outcome = rule.outcome.strip().lower()
        headers = [h.strip().lower() for h in (rule.row_headers + rule.col_headers)]
        if outcome and outcome in headers:
            self_echo += 1
    echo_ratio = self_echo / max(1, len(rules))

    # Shape-heuristic header checks (numeric / placeholder) only apply when
    # the headers could have been MISIDENTIFIED by the parser. Cells that
    # the source explicitly marked as headers are authoritative —
    # financial reports legitimately label columns with years like "2024",
    # and the gate must not second-guess source-authored <th>. A row that
    # simple_repair promoted is a guess and gets no such trust.
    has_source_headers = (
        source_headers
        if source_headers is not None
        else any(cell.get("is_thead", False) for row in grid for cell in row if cell)
    )

    # Penalize numeric column headers — real headers are text labels, not values.
    # A column header like "25.000" or "· 12,000" signals the first row was
    # data, not a header.  Strip common currency/bullet noise before checking.
    #
    # Flag a RULE only when the ENTIRE column-header stack is numeric. Multi-
    # level headers where the bottom level is numeric (e.g. a year label
    # '2018' under a text group 'Year Ended December 31,') are legitimate
    # financial / statistical / sports tables and must not trigger the guard.
    def _is_numeric_token(h: str) -> bool:
        stripped = re.sub(r"[\s\$€£¥·•\-\+,.]", "", h.strip())
        # A bare year is a label ("2025" over a column of figures).
        if re.fullmatch(r"(19|20)\d\d", h.strip()):
            return False
        return bool(stripped) and stripped.isdigit()

    def _is_placeholder_token(h: str) -> bool:
        return bool(re.match(r"^[_\-.\s]+$", h.strip()))

    rules_all_numeric_col = 0
    rules_all_placeholder_col = 0
    rules_with_col_headers = 0
    for rule in rules:
        if not rule.col_headers:
            continue
        rules_with_col_headers += 1
        if all(_is_numeric_token(h) for h in rule.col_headers):
            rules_all_numeric_col += 1
        if all(_is_placeholder_token(h) for h in rule.col_headers):
            rules_all_placeholder_col += 1
    numeric_header_ratio = rules_all_numeric_col / max(1, rules_with_col_headers)
    placeholder_header_ratio = rules_all_placeholder_col / max(1, rules_with_col_headers)

    score = (
        (0.45 * coverage)
        + (0.30 * header_ratio)
        + (0.10 * (1.0 - echo_ratio))
        + (0.10 * (1.0 - duplicate_ratio))
        + (0.05 * (1.0 - conflict_ratio))
    )

    reasons: List[str] = []
    if coverage < 0.60:
        reasons.append("low_coverage")
    # Structural invariant for rules mode: every rule must carry at least
    # one header. A rule with zero headers is indistinguishable from flat
    # cell text — rules format implies a header relationship that doesn't
    # exist if no header was found. Fires universally, not on a threshold.
    if len(rules) > 0 and header_ratio < 1.0:
        reasons.append("low_header_attachment")
    if echo_ratio > 0.50:
        reasons.append("high_self_echo")
    # One logical grid position must not carry multiple source cells. A valid
    # rowspan/colspan expands one origin across many positions, but two origins
    # at the same position means the source geometry overlaps. Fail open instead
    # of emitting a rule for an ambiguous slot.
    if duplicate_ratio > 0:
        reasons.append("high_duplicate_positions")
    if conflict_ratio > 0:
        reasons.append("high_position_conflict")
    if not has_source_headers and numeric_header_ratio > 0.30:
        reasons.append("numeric_column_headers")
    elif source_headers is False and any(
        cell.get("is_thead", False) and _ENDS_IN_AMOUNT.search(cell.get("text") or "")
        for row in grid
        for cell in row
        if cell
    ):
        # A row nobody marked as a header and that prints an amount is a line
        # item (a receipt's first row), whatever share of the rules it touches.
        reasons.append("numeric_column_headers")
    if not has_source_headers and placeholder_header_ratio > 0.30:
        reasons.append("placeholder_column_headers")

    # Detect column-header coverage gaps: the table has column headers for some
    # rules but not for others. This happens when the header rows cover fewer
    # columns than the data rows (e.g. a multi-level header that forgets to
    # allocate a slot for the row-label column, shifting all column labels one
    # position and leaving the rightmost data column without any label).
    # Only fires when the table has at least some column headers — a table with
    # only row headers is fine (zero column headers everywhere is intentional).
    rules_with_col = sum(1 for r in rules if r.col_headers)
    rules_without_col = sum(1 for r in rules if not r.col_headers)
    if rules_with_col > 0 and rules_without_col > 0:
        reasons.append("partial_column_coverage")

    # Keep threshold modest so we only fail on clearly weak parses.
    gate_ok = score >= 0.45 and not reasons
    return GateResult(ok=gate_ok, score=score, reasons=reasons)
