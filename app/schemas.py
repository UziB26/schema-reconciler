"""Strict Pydantic v2 data models for normalized schemas, diffs, findings, and reports."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DataType = Literal[
    "string",
    "integer",
    "decimal",
    "float",
    "boolean",
    "date",
    "datetime",
    "array",
    "object",
    "null",
    "unknown",
]

DetectedFormat = Literal[
    "json_schema",
    "json_payload",
    "xml_xsd",
    "xml_payload",
    "csv",
    "sql_ddl",
    "fix_tag_value",
]

ChangeType = Literal[
    "removed",
    "added",
    "type_changed",
    "precision_narrowed",
    "nullability_tightened",
    "length_shortened",
    "enum_restricted",
    "unchanged",
]

SeverityLevel = Literal["critical", "high", "medium", "low"]

FindingCategory = Literal[
    "silent_truncation",
    "renamed_or_moved_field",
    "breaking_removal",
    "null_contract_violation",
    "date_or_timezone_drift",
    "enum_mismatch",
    "safe_addition",
]


class NormalizedField(BaseModel):
    """Canonical representation of a single field across any supported schema/payload format."""

    path: str
    data_type: DataType
    nullable: bool = True
    precision: int | None = None
    scale: int | None = None
    max_length: int | None = None
    enum_values: list[str] = Field(default_factory=list)
    sample_value: str | None = None


class NormalizedSchema(BaseModel):
    """Normalized structural view of an input schema or sample data artifact."""

    source_name: str
    detected_format: DetectedFormat
    fields: list[NormalizedField] = Field(default_factory=list)


class RawFieldDiff(BaseModel):
    """Deterministic structural difference computed before LLM semantic reasoning."""

    change_type: ChangeType
    source_path: str | None = None
    target_path: str | None = None
    old_spec: str
    new_spec: str
    is_breaking_mechanically: bool


class SemanticFinding(BaseModel):
    """Business/financial impact finding synthesized from structural diffs."""

    severity: SeverityLevel
    category: FindingCategory
    source_path: str | None = None
    target_path: str | None = None
    title: str
    financial_or_data_impact: str
    recommended_mapping_rule: str


class SemanticAnalysisPayload(BaseModel):
    """Strict structured response expected from the LLM semantic analysis stage."""

    executive_summary: str
    findings: list[SemanticFinding] = Field(default_factory=list)


class ValidatorCodePayload(BaseModel):
    """Strict structured response expected from the LLM validator codegen stage."""

    validator_code: str


class ReconciliationReport(BaseModel):
    """Complete reconciliation output combining deterministic diffs, semantic findings, and validator script."""

    source_name: str
    target_name: str
    detected_formats: tuple[str, str]
    executive_summary: str
    safe_to_migrate: bool
    raw_diffs: list[RawFieldDiff] = Field(default_factory=list)
    findings: list[SemanticFinding] = Field(default_factory=list)
    generated_validator_code: str
    total_tokens: int = 0
    elapsed_seconds: float = 0.0
