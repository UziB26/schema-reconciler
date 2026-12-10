"""Unit tests for the deterministic structural diff engine."""

from __future__ import annotations

from app.diff_engine import compute_structural_diff
from app.parsers import parse_artifact


def test_diff_detects_scale_narrowing_nullability_and_removals() -> None:
    src_sql = """
    CREATE TABLE trades (
        trade_id VARCHAR(36) NOT NULL,
        cpty_id VARCHAR(20) NOT NULL,
        fx_rate DECIMAL(18,6) NOT NULL,
        settlement_ccy VARCHAR(3) NULL,
        desk_name VARCHAR(64) NULL,
        status VARCHAR(16) NOT NULL CHECK (status IN ('NEW', 'AMENDED', 'CANCELLED'))
    );
    """
    tgt_sql = """
    CREATE TABLE trades (
        trade_id VARCHAR(36) NOT NULL,
        counterparty_lei VARCHAR(20) NOT NULL,
        fx_rate DECIMAL(18,2) NOT NULL,
        settlement_ccy VARCHAR(3) NOT NULL,
        desk_name VARCHAR(16) NULL,
        status VARCHAR(16) NOT NULL CHECK (status IN ('NEW', 'CANCELLED')),
        audit_note VARCHAR(128) NULL
    );
    """
    src = parse_artifact(raw_text=src_sql, name="v1.sql")
    tgt = parse_artifact(raw_text=tgt_sql, name="v2.sql")

    diffs = compute_structural_diff(src, tgt)
    by_key = {(d.change_type, d.source_path, d.target_path): d for d in diffs}

    # Scale narrowing DECIMAL(18,6) -> DECIMAL(18,2)
    prec_diff = by_key[("precision_narrowed", "trades.fx_rate", "trades.fx_rate")]
    assert prec_diff.is_breaking_mechanically is True
    assert "decimal(18,6)" in prec_diff.old_spec
    assert "decimal(18,2)" in prec_diff.new_spec

    # Nullability tightening
    null_diff = by_key[("nullability_tightened", "trades.settlement_ccy", "trades.settlement_ccy")]
    assert null_diff.is_breaking_mechanically is True

    # Length shortened
    len_diff = by_key[("length_shortened", "trades.desk_name", "trades.desk_name")]
    assert len_diff.is_breaking_mechanically is True

    # Enum restricted
    enum_diff = by_key[("enum_restricted", "trades.status", "trades.status")]
    assert enum_diff.is_breaking_mechanically is True

    # Removed & added fields exposed for rename matching
    rem_diff = by_key[("removed", "trades.cpty_id", None)]
    assert rem_diff.is_breaking_mechanically is True

    req_add = by_key[("added", None, "trades.counterparty_lei")]
    assert req_add.is_breaking_mechanically is True

    opt_add = by_key[("added", None, "trades.audit_note")]
    assert opt_add.is_breaking_mechanically is False

    # Unchanged field preserved
    unchanged = by_key[("unchanged", "trades.trade_id", "trades.trade_id")]
    assert unchanged.is_breaking_mechanically is False


def test_diff_detects_breaking_and_non_breaking_type_changes() -> None:
    src_sql = """
    CREATE TABLE prices (
        price DECIMAL(18,4) NOT NULL,
        lot_count INT NOT NULL
    );
    """
    tgt_sql = """
    CREATE TABLE prices (
        price VARCHAR(32) NOT NULL,
        lot_count DECIMAL(18,2) NOT NULL
    );
    """
    diffs = compute_structural_diff(
        parse_artifact(raw_text=src_sql, name="src.sql"),
        parse_artifact(raw_text=tgt_sql, name="tgt.sql"),
    )
    by_path = {d.source_path: d for d in diffs}

    assert by_path["prices.price"].change_type == "type_changed"
    assert by_path["prices.price"].is_breaking_mechanically is True

    # integer -> decimal is a safe widening
    assert by_path["prices.lot_count"].change_type == "type_changed"
    assert by_path["prices.lot_count"].is_breaking_mechanically is False
