"""Typer CLI for Financial Data & Schema Reconciliation Diff Assistant."""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import io
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from app.analyzer import reconcile_schemas
from app.config import get_settings
from app.exporter import export_html, export_markdown, export_validator
from app.schemas import ReconciliationReport

cli = typer.Typer(
    name="schema-reconciler",
    help="Financial Data & Schema Reconciliation Diff Assistant (Spark by Elenjical ready).",
    no_args_is_help=True,
)
console = Console()

SEVERITY_STYLES = {
    "critical": "bold red",
    "high": "bold dark_orange",
    "medium": "bold yellow",
    "low": "bold green",
}


def _print_report(report: ReconciliationReport) -> None:
    status_style = "bold green" if report.safe_to_migrate else "bold red"
    status_text = (
        "SAFE TO MIGRATE" if report.safe_to_migrate else "BLOCKED — BREAKING RISKS DETECTED"
    )

    console.print(
        Panel(
            f"[{status_style}]{status_text}[/{status_style}]\n\n"
            f"{report.executive_summary}\n\n"
            f"[dim]Formats: {report.detected_formats[0]} -> {report.detected_formats[1]} | "
            f"Diffs: {len(report.raw_diffs)} | Findings: {len(report.findings)} | "
            f"Tokens: {report.total_tokens} | Elapsed: {report.elapsed_seconds:.2f}s[/dim]",
            title=f"Reconciliation: {report.source_name} -> {report.target_name}",
            border_style="green" if report.safe_to_migrate else "red",
        )
    )

    table = Table(title="Semantic Impact Findings", show_lines=True)
    table.add_column("Severity", width=10)
    table.add_column("Category", style="cyan", width=24)
    table.add_column("Source -> Target", style="white")
    table.add_column("Financial / Data Impact")
    table.add_column("Recommended Mapping Rule", style="dim")

    for finding in report.findings:
        sev_style = SEVERITY_STYLES.get(finding.severity, "white")
        path_pair = f"{finding.source_path or '—'} -> {finding.target_path or '—'}"
        table.add_row(
            f"[{sev_style}]{finding.severity.upper()}[/{sev_style}]",
            finding.category,
            path_pair,
            f"[bold]{finding.title}[/bold]\n{finding.financial_or_data_impact}",
            finding.recommended_mapping_rule,
        )

    console.print(table)


@cli.command("diff")
def diff_cmd(
    source_file: Annotated[
        Path,
        typer.Argument(exists=True, readable=True, help="Source schema or sample payload file."),
    ],
    target_file: Annotated[
        Path,
        typer.Argument(exists=True, readable=True, help="Target schema or sample payload file."),
    ],
    hints: Annotated[
        str | None,
        typer.Option("--hints", help="Optional domain context / mapping hints."),
    ] = None,
    out_dir: Annotated[
        Path,
        typer.Option("--out-dir", help="Output directory for generated artifacts."),
    ] = Path("./reconcile-out"),
    html: Annotated[
        bool,
        typer.Option("--html", help="Also export a standalone HTML visual diff report."),
    ] = False,
) -> None:
    """Compare source and target schemas/payloads, run Spark semantic analysis, and generate a batch validator."""
    settings = get_settings()
    console.print(
        f"[cyan]Provider:[/cyan] {settings.resolved_provider} | "
        f"[cyan]Model:[/cyan] {settings.resolved_model} | "
        f"[cyan]Stream:[/cyan] {settings.resolved_stream}"
    )

    with console.status("Parsing artifacts, computing diffs, and analyzing with LLM..."):
        report = asyncio.run(
            reconcile_schemas(
                source_path=source_file,
                target_path=target_file,
                config=settings,
                mapping_hints=hints,
            )
        )

    _print_report(report)

    md_path = export_markdown(report, out_dir / "RECONCILIATION_REPORT.md")
    py_path = export_validator(report, out_dir / "validate_migration.py")
    console.print(f"[green]Wrote Markdown report:[/green] {md_path}")
    console.print(f"[green]Wrote Python validator:[/green] {py_path}")
    if html:
        html_path = export_html(report, out_dir / "RECONCILIATION_REPORT.html")
        console.print(f"[green]Wrote HTML diff view:[/green] {html_path}")


def _load_batch_records(data_file: Path) -> list[dict[str, Any] | str]:
    """Load records from JSON, JSONL, CSV, XML, or FIX batch data files."""
    text = data_file.read_text(encoding="utf-8").strip()
    if not text:
        return []

    suffix = data_file.suffix.lower()
    if suffix == ".json" or text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except json.JSONDecodeError:
            # Try JSONL
            records: list[dict[str, Any] | str] = []
            for line in text.splitlines():
                line = line.strip()
                if line:
                    records.append(json.loads(line))
            return records

    if suffix == ".jsonl":
        return [json.loads(ln) for ln in text.splitlines() if ln.strip()]

    if suffix == ".xml" or text.startswith("<"):
        root = ET.fromstring(text)
        children = list(root)
        # If root wraps repeated record tags, yield each child XML string; else yield the whole document
        if len(children) > 1 and len({ch.tag for ch in children}) == 1:
            return [ET.tostring(ch, encoding="unicode") for ch in children]
        return [text]

    if suffix == ".fix" or "8=FIX" in text:
        return [ln.strip() for ln in text.splitlines() if ln.strip()]

    # Default CSV
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader]


def _load_validator_module(script_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("generated_validator", script_path)
    if spec is None or spec.loader is None:
        raise typer.BadParameter(f"Cannot load Python module from {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "validate_record"):
        raise typer.BadParameter(f"{script_path} does not define a top-level `validate_record` function.")
    return module


@cli.command("validate-batch")
def validate_batch_cmd(
    validator_script: Annotated[
        Path,
        typer.Argument(exists=True, readable=True, help="Generated validate_migration.py script."),
    ],
    data_file: Annotated[
        Path,
        typer.Argument(
            exists=True,
            readable=True,
            help="Target JSON, JSONL, CSV, XML, or FIX batch data file.",
        ),
    ],
) -> None:
    """Execute a generated migration validator script against a target data file."""
    module = _load_validator_module(validator_script)
    validate_record = module.validate_record

    if hasattr(module, "load_records"):
        records = module.load_records(data_file)
    else:
        records = _load_batch_records(data_file)

    passed = 0
    failed = 0
    failure_rows: list[tuple[int, list[str]]] = []

    for idx, record in enumerate(records, start=1):
        errs = validate_record(record)
        if errs:
            failed += 1
            failure_rows.append((idx, list(errs)))
        else:
            passed += 1

    summary = Table(title=f"Batch Validation Summary: {data_file.name}")
    summary.add_column("Metric", style="bold")
    summary.add_column("Count", justify="right")
    summary.add_row("Total Records", str(len(records)))
    summary.add_row("[green]Passed[/green]", f"[green]{passed}[/green]")
    summary.add_row("[red]Failed[/red]", f"[red]{failed}[/red]")
    console.print(summary)

    if failure_rows:
        err_table = Table(title="Validation Errors (up to 25 shown)", show_lines=True)
        err_table.add_column("Record #", justify="right", width=10)
        err_table.add_column("Errors", style="red")
        for rec_idx, errs in failure_rows[:25]:
            err_table.add_row(str(rec_idx), "\n".join(f"- {e}" for e in errs))
        console.print(err_table)
        raise typer.Exit(code=1)


@cli.command("serve")
def serve_cmd(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Bind port number.")] = 8081,
) -> None:
    """Launch the local FastAPI side-by-side schema diff workbench."""
    console.print(f"[bold cyan]Starting Schema Reconciler Workbench at http://{host}:{port}[/bold cyan]")
    uvicorn.run("app.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    cli()
