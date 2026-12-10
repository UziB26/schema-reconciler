"""Semantic impact analyzer and AST-verified Python migration validator generator."""

from __future__ import annotations

import ast
import json
import re
import time
import uuid
from pathlib import Path

from app.config import Settings
from app.diff_engine import compute_structural_diff
from app.llm_client import AsyncLLMClient
from app.parsers import parse_artifact
from app.schemas import (
    NormalizedSchema,
    RawFieldDiff,
    ReconciliationReport,
    SemanticAnalysisPayload,
    SemanticFinding,
    ValidatorCodePayload,
)

ANALYZE_SYSTEM_PROMPT = """You are a Principal Financial Data Architect specializing in institutional trading, settlement, and regulatory data migrations (FpML, FIX, ISO 20022, Murex MxML, SQL warehouses, JSON APIs).

Your task: analyze deterministic structural diffs between a SOURCE schema/payload and a TARGET schema/payload, detect probable field renames/relocations across removed & added paths, assess financial/data integrity risk, and recommend exact transformation/mapping rules.

Scoring policy:
- "critical": silent decimal precision/scale truncation on prices, FX rates, notionals, quantities, or accruals; breaking removals of required business identifiers/monetary fields; incompatible date/timestamp/timezone shifts; type changes causing silent data loss (e.g. decimal -> integer or float).
- "high": nullability tightened without defaults; enum values dropped that could reject live trades; string max_length shortened on IDs/LEIs/ISINs; required target fields added with no source equivalent.
- "medium": renamed or structurally moved fields that require an explicit ETL mapping rule; non-breaking type conversions requiring explicit formatting.
- "low": backward-compatible nullable additions or benign metadata changes.

Allowed category values:
- "silent_truncation"
- "renamed_or_moved_field"
- "breaking_removal"
- "null_contract_violation"
- "date_or_timezone_drift"
- "enum_mismatch"
- "safe_addition"

Return ONLY a valid JSON object matching this exact instance template (no markdown prose outside JSON):
{
  "executive_summary": "Concise 2-4 sentence executive readiness assessment citing exact breaking risks.",
  "findings": [
    {
      "severity": "critical",
      "category": "silent_truncation",
      "source_path": "trades.fx_rate",
      "target_path": "trades.fx_rate",
      "title": "FX rate decimal scale narrowed from 6 to 2",
      "financial_or_data_impact": "Decimal scale reduced from 6 to 2—will silently truncate FX rates or sub-cent accruals.",
      "recommended_mapping_rule": "Halt migration and widen target column to DECIMAL(18,6) or retain 6 fractional digits with explicit ROUND_HALF_EVEN audit check."
    }
  ]
}
"""

CODEGEN_SYSTEM_PROMPT = """You are a Senior Python Financial Systems Engineer.
Generate a complete, standalone, runnable Python 3.12+ batch validation script that validates target records against source schema contracts and reconciliation findings.

STRICT REQUIREMENTS:
1. Use ONLY Python standard library modules (`json`, `xml.etree.ElementTree`, `csv`, `decimal`, `datetime`, `pathlib`, `sys`, `argparse`, `re`). NO third-party imports.
2. Define a top-level function with exact signature:
   `def validate_record(record: dict | str) -> list[str]:`
   which returns a list of human-readable validation error strings (empty list means valid).
3. Inside `validate_record`, check:
   - Missing required fields / null contract violations
   - Decimal precision/scale truncation (using `decimal.Decimal`, never float!)
   - Type mismatches (integer, decimal, date/datetime ISO format, boolean)
   - String max_length overflows
   - Disallowed enum values
4. Include a `load_records(file_path: Path) -> list[dict | str]` helper supporting JSON (object, array, or JSONL), CSV, XML, and FIX tag=value lines, plus an `if __name__ == "__main__":` CLI entry point that takes a data file path, validates all records, prints JSON summary (`{"total": ..., "passed": ..., "failed": ..., "errors": [...]}`), and exits with code 0 if all pass or 1 if any fail.
5. Ensure the script is 100% syntactically valid Python with proper escaping inside the JSON string.

Return ONLY a valid JSON object matching this exact instance template:
{
  "validator_code": "from __future__ import annotations\\n\\nimport argparse\\n..."
}
"""

CODE_FENCE_RE = re.compile(r"^```(?:python|py)?\s*\n(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


def _clean_python_code(raw_code: str) -> str:
    cleaned = raw_code.strip()
    match = CODE_FENCE_RE.match(cleaned)
    if match:
        cleaned = match.group(1).strip()
    return cleaned + "\n"


def _verify_validator_ast(code: str) -> None:
    """Validate that generated code parses via ast.parse and defines validate_record."""
    tree = ast.parse(code)
    has_validate_record = any(
        isinstance(node, ast.FunctionDef) and node.name == "validate_record"
        for node in tree.body
    )
    if not has_validate_record:
        raise SyntaxError("Generated validator must define a top-level `validate_record(record)` function.")


def _build_analyze_user_prompt(
    source: NormalizedSchema,
    target: NormalizedSchema,
    raw_diffs: list[RawFieldDiff],
    mapping_hints: str | None,
) -> str:
    removed_paths = [d.source_path for d in raw_diffs if d.change_type == "removed" and d.source_path]
    added_paths = [d.target_path for d in raw_diffs if d.change_type == "added" and d.target_path]
    non_unchanged = [d.model_dump() for d in raw_diffs if d.change_type != "unchanged"]

    payload = {
        "mapping_hints": mapping_hints or "None provided",
        "source_schema": source.model_dump(),
        "target_schema": target.model_dump(),
        "removed_paths_for_rename_matching": removed_paths,
        "added_paths_for_rename_matching": added_paths,
        "structural_diffs": non_unchanged,
        "unchanged_field_count": sum(1 for d in raw_diffs if d.change_type == "unchanged"),
    }
    return (
        "Analyze the following financial schema reconciliation context and produce the JSON report.\n"
        "Carefully match any probable renamed or relocated fields between "
        "`removed_paths_for_rename_matching` and `added_paths_for_rename_matching`.\n\n"
        f"{json.dumps(payload, indent=2)}"
    )


def _build_codegen_user_prompt(
    source: NormalizedSchema,
    target: NormalizedSchema,
    raw_diffs: list[RawFieldDiff],
    findings: list[SemanticFinding],
) -> str:
    payload = {
        "source_name": source.source_name,
        "target_name": target.source_name,
        "source_format": source.detected_format,
        "target_format": target.detected_format,
        "source_fields": [f.model_dump() for f in source.fields],
        "target_fields": [f.model_dump() for f in target.fields],
        "raw_diffs": [d.model_dump() for d in raw_diffs if d.change_type != "unchanged"],
        "semantic_findings": [f.model_dump() for f in findings],
    }
    return (
        "Generate the standalone stdlib-only Python migration validator script for the following "
        "schema reconciliation specification:\n\n"
        f"{json.dumps(payload, indent=2)}"
    )


async def reconcile_schemas(
    source_path: Path | None,
    target_path: Path | None,
    config: Settings,
    mapping_hints: str | None = None,
    *,
    source_text: str | None = None,
    target_text: str | None = None,
    source_name: str = "source",
    target_name: str = "target",
    llm_client: AsyncLLMClient | None = None,
) -> ReconciliationReport:
    """Parse source & target artifacts, diff deterministically, analyze via Spark, and generate verified validator."""
    start_ts = time.perf_counter()
    trace_id = str(uuid.uuid4())

    source_schema = parse_artifact(
        file_path=source_path,
        raw_text=source_text,
        name=source_path.name if source_path is not None else source_name,
    )
    target_schema = parse_artifact(
        file_path=target_path,
        raw_text=target_text,
        name=target_path.name if target_path is not None else target_name,
    )

    raw_diffs = compute_structural_diff(source_schema, target_schema)

    owns_client = llm_client is None
    client = llm_client or AsyncLLMClient(config=config, trace_id=trace_id)
    total_tokens = 0

    try:
        # Stage 1: Semantic impact analysis & rename pairing
        analyze_prompt = _build_analyze_user_prompt(
            source=source_schema,
            target=target_schema,
            raw_diffs=raw_diffs,
            mapping_hints=mapping_hints,
        )
        analysis_result, analyze_tokens = await client.complete_structured(
            stage="analyze",
            system_prompt=ANALYZE_SYSTEM_PROMPT,
            user_prompt=analyze_prompt,
            response_model=SemanticAnalysisPayload,
            temperature=0.1,
            trace_id=trace_id,
        )
        total_tokens += analyze_tokens

        findings = analysis_result.findings
        safe_to_migrate = not any(f.severity in ("critical", "high") for f in findings)

        # Stage 2: Verified standalone Python batch validator codegen
        codegen_prompt = _build_codegen_user_prompt(
            source=source_schema,
            target=target_schema,
            raw_diffs=raw_diffs,
            findings=findings,
        )
        code_payload, code_tokens = await client.complete_structured(
            stage="codegen",
            system_prompt=CODEGEN_SYSTEM_PROMPT,
            user_prompt=codegen_prompt,
            response_model=ValidatorCodePayload,
            temperature=0.1,
            trace_id=trace_id,
        )
        total_tokens += code_tokens
        validator_code = _clean_python_code(code_payload.validator_code)

        # Validate generated Python syntax via ast.parse; retry once on failure
        try:
            _verify_validator_ast(validator_code)
        except SyntaxError as syntax_err:
            retry_prompt = (
                f"{codegen_prompt}\n\n"
                f"PREVIOUS ATTEMPT FAILED `ast.parse` WITH ERROR:\n{syntax_err}\n"
                "Fix the Python syntax error and return valid JSON with a syntactically valid "
                "`validator_code` defining `def validate_record(record: dict | str) -> list[str]:`."
            )
            retry_payload, retry_tokens = await client.complete_structured(
                stage="codegen",
                system_prompt=CODEGEN_SYSTEM_PROMPT,
                user_prompt=retry_prompt,
                response_model=ValidatorCodePayload,
                temperature=0.0,
                trace_id=trace_id,
            )
            total_tokens += retry_tokens
            validator_code = _clean_python_code(retry_payload.validator_code)
            _verify_validator_ast(validator_code)

    finally:
        if owns_client:
            await client.close()

    elapsed_seconds = round(time.perf_counter() - start_ts, 3)

    return ReconciliationReport(
        source_name=source_schema.source_name,
        target_name=target_schema.source_name,
        detected_formats=(source_schema.detected_format, target_schema.detected_format),
        executive_summary=analysis_result.executive_summary,
        safe_to_migrate=safe_to_migrate,
        raw_diffs=raw_diffs,
        findings=findings,
        generated_validator_code=validator_code,
        total_tokens=total_tokens,
        elapsed_seconds=elapsed_seconds,
    )
