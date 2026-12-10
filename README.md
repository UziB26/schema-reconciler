# Financial Data & Schema Reconciliation Diff Assistant (`schema-reconciler`)

A standalone Python 3.12+ tool for reconciling financial schemas and sample data payloads across heterogeneous formats, combining deterministic structural diffing with **Spark by Elenjical (`ornith-1.5-35b`)** semantic risk analysis and AST-verified Python batch validator generation.

## Features

- **Deterministic Multi-Format Parsers (`app/parsers.py`)**:
  - JSON Schema (`$schema`, `properties`, `required`, `$ref`, `multipleOf`, `maxLength`, `enum`)
  - Sample JSON payloads (nested paths, exact `Decimal` precision/scale, ISO `date`/`datetime`, arrays)
  - XML Schema (XSD) (`xs:restriction`, `totalDigits`, `fractionDigits`, `maxLength`, `enumeration`) & sample XML payloads
  - CSV headers + sample rows (type inference, nullability, decimal scale, string length)
  - SQL DDL (`CREATE TABLE` with `DECIMAL(P,S)`, `NUMERIC(P,S)`, `VARCHAR(N)`, `NOT NULL`, `CHECK IN`)
  - FIX tag=value messages (`8=FIX...`, SOH `\x01` or `|` delimited, standard + custom tags)
- **Deterministic Structural Diff Engine (`app/diff_engine.py`)**:
  - Flags removals, additions, type changes, numeric precision/scale narrowing, nullability tightening, string length shortening, and enum restrictions before invoking the LLM.
- **First-Class Spark by Elenjical Support (`app/config.py`, `app/llm_client.py`)**:
  - Auto-detects Spark from `ej_` keys, `ELENJICAL_API_KEY` / `SPARK_API_KEY`, Spark URLs, or `ornith` / `elenjical/` model names.
  - Injects Elenjical attribution & trace headers (`X-Elenjical-Client`, `X-Elenjical-Prompt`, `X-Elenjical-Prompt-Version`, `X-Elenjical-Trace`).
  - Consumes SSE streaming chunks (`LLM_STREAM=auto` resolves to `True` for Spark), handles `429`/`5xx` retries with `Retry-After` + jittered exponential backoff, and applies reverse fenced-block JSON extraction + automatic format-repair retry.
- **Semantic Impact Analysis & AST-Verified Validator Codegen (`app/analyzer.py`)**:
  - Pairs probable renamed/moved fields across removed & added paths.
  - Scores financial impact (`critical` / `high` / `medium` / `low`) and sets `safe_to_migrate = False` when any `critical` or `high` risk exists.
  - Generates a standalone stdlib-only `validate_migration.py` script verified with `ast.parse`.
- **CLI & Interactive Web Workbench (`cli.py`, `app/main.py`, `app/exporter.py`)**:
  - Exports Markdown (`RECONCILIATION_REPORT.md`), standalone HTML diff view (`RECONCILIATION_REPORT.html`), and runnable `validate_migration.py`.

## Quick Start

```bash
cd schema-reconciler
cp .env.example .env
# Edit .env with your Spark (ej_...) or OpenAI-compatible API key
```

### CLI Usage

```bash
# Reconcile two schemas or sample payloads and export Markdown, HTML, and validator script
uv run python cli.py diff source_v1.sql target_v2.sql \
  --hints "Murex MxML v3.1 to v3.2 FX trade export" \
  --out-dir ./reconcile-out \
  --html

# Execute the generated validator against a live batch file (JSON, JSONL, CSV, XML, FIX)
uv run python cli.py validate-batch ./reconcile-out/validate_migration.py ./sample_batch.json

# Launch the interactive FastAPI side-by-side schema workbench
uv run python cli.py serve --port 8081
```

## Development & Testing

```bash
uv run pytest
uv run ruff check .
```
