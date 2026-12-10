"""Unit tests for semantic reconciliation analyzer, AST validator verification, and exporters."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.analyzer import reconcile_schemas
from app.config import Settings
from app.exporter import export_html, export_markdown, export_validator
from app.llm_client import AsyncLLMClient

VALID_GENERATED_VALIDATOR = '''from __future__ import annotations

import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path


def validate_record(record: dict | str) -> list[str]:
    errors: list[str] = []
    if isinstance(record, str):
        record = json.loads(record)
    rate = record.get("fx_rate")
    if rate is None:
        errors.append("fx_rate is required")
    else:
        try:
            d = Decimal(str(rate))
            exp = d.as_tuple().exponent
            if isinstance(exp, int) and -exp > 2:
                errors.append(f"fx_rate scale {-exp} exceeds target DECIMAL(18,2) limit")
        except InvalidOperation:
            errors.append("fx_rate is not a valid decimal")
    return errors


if __name__ == "__main__":
    data_path = Path(sys.argv[1])
    rows = json.loads(data_path.read_text(encoding="utf-8"))
    if isinstance(rows, dict):
        rows = [rows]
    failures = [errs for row in rows if (errs := validate_record(row))]
    print(json.dumps({"total": len(rows), "failed": len(failures)}))
    sys.exit(1 if failures else 0)
'''


def _make_mock_openai(contents: list[str]) -> Any:
    idx = 0
    captured_headers: list[dict[str, str]] = []

    async def fake_create(**kwargs: Any) -> Any:
        nonlocal idx
        captured_headers.append(kwargs.get("extra_headers", {}))
        content = contents[idx]
        idx += 1
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=200, completion_tokens=100, total_tokens=300),
        )

    async def fake_close() -> None:
        return None

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)),
        close=fake_close,
        captured_headers=captured_headers,
    )


@pytest.mark.asyncio
async def test_reconcile_schemas_blocks_on_precision_truncation_and_validates_ast(
    tmp_path: Path,
) -> None:
    src_file = tmp_path / "fx_v1.sql"
    tgt_file = tmp_path / "fx_v2.sql"
    src_file.write_text(
        """
        CREATE TABLE fx_trades (
            trade_id VARCHAR(36) NOT NULL,
            cpty_id VARCHAR(20) NOT NULL,
            fx_rate DECIMAL(18,6) NOT NULL
        );
        """,
        encoding="utf-8",
    )
    tgt_file.write_text(
        """
        CREATE TABLE fx_trades (
            trade_id VARCHAR(36) NOT NULL,
            counterparty_lei VARCHAR(20) NOT NULL,
            fx_rate DECIMAL(18,2) NOT NULL
        );
        """,
        encoding="utf-8",
    )

    analyze_json = json.dumps(
        {
            "executive_summary": "Migration blocked due to critical FX rate decimal truncation from scale 6 to scale 2.",
            "findings": [
                {
                    "severity": "critical",
                    "category": "silent_truncation",
                    "source_path": "fx_trades.fx_rate",
                    "target_path": "fx_trades.fx_rate",
                    "title": "FX rate scale narrowed from 6 to 2",
                    "financial_or_data_impact": "Decimal scale reduced from 6 to 2—will silently truncate FX rates or sub-cent accruals.",
                    "recommended_mapping_rule": "Alter target fx_rate column to DECIMAL(18,6) before migration.",
                },
                {
                    "severity": "medium",
                    "category": "renamed_or_moved_field",
                    "source_path": "fx_trades.cpty_id",
                    "target_path": "fx_trades.counterparty_lei",
                    "title": "Counterparty identifier renamed",
                    "financial_or_data_impact": "Unmapped ETL loads will fail NOT NULL constraint on counterparty_lei.",
                    "recommended_mapping_rule": "Map fx_trades.cpty_id -> fx_trades.counterparty_lei.",
                },
            ],
        }
    )
    codegen_json = json.dumps({"validator_code": VALID_GENERATED_VALIDATOR})

    cfg = Settings(_env_file=None, LLM_API_KEY="ej_test_spark", LLM_STREAM="false")
    mock_openai = _make_mock_openai([analyze_json, codegen_json])
    llm_client = AsyncLLMClient(cfg, trace_id="run-trace-01", client=mock_openai)

    report = await reconcile_schemas(
        source_path=src_file,
        target_path=tgt_file,
        config=cfg,
        mapping_hints="Treasury FX migration",
        llm_client=llm_client,
    )

    assert report.safe_to_migrate is False
    assert report.detected_formats == ("sql_ddl", "sql_ddl")
    assert report.total_tokens == 600
    assert any(d.change_type == "precision_narrowed" for d in report.raw_diffs)
    assert any(f.severity == "critical" and f.category == "silent_truncation" for f in report.findings)

    # Verify AST validity of generated Python validator script
    tree = ast.parse(report.generated_validator_code)
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == "validate_record"
        for node in tree.body
    )

    # Verify Spark headers share the same per-run trace across stages
    assert mock_openai.captured_headers[0]["X-Elenjical-Prompt"] == "schema-reconciler:analyze"
    assert mock_openai.captured_headers[1]["X-Elenjical-Prompt"] == "schema-reconciler:codegen"
    assert (
        mock_openai.captured_headers[0]["X-Elenjical-Trace"]
        == mock_openai.captured_headers[1]["X-Elenjical-Trace"]
    )

    # Verify exporters write valid Markdown, HTML, and Python files
    md_out = export_markdown(report, tmp_path / "out" / "RECONCILIATION_REPORT.md")
    html_out = export_html(report, tmp_path / "out" / "RECONCILIATION_REPORT.html")
    py_out = export_validator(report, tmp_path / "out" / "validate_migration.py")

    assert "DO NOT MIGRATE" in md_out.read_text(encoding="utf-8")
    assert "BLOCKED" in html_out.read_text(encoding="utf-8")
    assert ast.parse(py_out.read_text(encoding="utf-8")) is not None


@pytest.mark.asyncio
async def test_reconcile_schemas_retries_once_on_codegen_syntax_error() -> None:
    analyze_json = json.dumps(
        {
            "executive_summary": "Only a safe nullable addition was detected.",
            "findings": [
                {
                    "severity": "low",
                    "category": "safe_addition",
                    "source_path": None,
                    "target_path": "trades.comment",
                    "title": "Nullable comment field added",
                    "financial_or_data_impact": "Backward compatible addition.",
                    "recommended_mapping_rule": "Default to NULL.",
                }
            ],
        }
    )
    broken_code_json = json.dumps({"validator_code": "def validate_record(record):\n    if True\n        return []"})
    fixed_code_json = json.dumps({"validator_code": VALID_GENERATED_VALIDATOR})

    cfg = Settings(_env_file=None, LLM_API_KEY="ej_test_spark", LLM_STREAM="false")
    mock_openai = _make_mock_openai([analyze_json, broken_code_json, fixed_code_json])
    llm_client = AsyncLLMClient(cfg, client=mock_openai)

    report = await reconcile_schemas(
        source_path=None,
        target_path=None,
        config=cfg,
        source_text="CREATE TABLE trades (id INT NOT NULL);",
        target_text="CREATE TABLE trades (id INT NOT NULL, comment VARCHAR(50) NULL);",
        source_name="v1.sql",
        target_name="v2.sql",
        llm_client=llm_client,
    )

    assert report.safe_to_migrate is True
    assert report.total_tokens == 900
    assert ast.parse(report.generated_validator_code) is not None


def test_cli_validate_batch_and_fastapi_workbench(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from app.main import app as fastapi_app
    from cli import cli as typer_cli

    validator_file = tmp_path / "validate_migration.py"
    validator_file.write_text(VALID_GENERATED_VALIDATOR, encoding="utf-8")

    # Passing batch
    good_batch = tmp_path / "good.json"
    good_batch.write_text(json.dumps([{"fx_rate": "1.08"}, {"fx_rate": "1.25"}]), encoding="utf-8")

    # Failing batch (scale 6 exceeds DECIMAL(18,2))
    bad_batch = tmp_path / "bad.json"
    bad_batch.write_text(json.dumps([{"fx_rate": "1.084525"}]), encoding="utf-8")

    runner = CliRunner()
    res_good = runner.invoke(typer_cli, ["validate-batch", str(validator_file), str(good_batch)])
    assert res_good.exit_code == 0

    res_bad = runner.invoke(typer_cli, ["validate-batch", str(validator_file), str(bad_batch)])
    assert res_bad.exit_code == 1
    assert "exceeds target DECIMAL(18,2)" in res_bad.output

    # FastAPI workbench & health endpoints
    client = TestClient(fastapi_app)
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "Schema Reconciler Workbench" in r_index.text

    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

