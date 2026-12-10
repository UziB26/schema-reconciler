"""Exporters for Markdown reports, standalone HTML diff views, and Python validator scripts."""

from __future__ import annotations

import html
from pathlib import Path

from app.schemas import ReconciliationReport


def _md_escape(value: str | None) -> str:
    if value is None:
        return "—"
    return value.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: ReconciliationReport) -> str:
    """Render a ReconciliationReport to a clean GitHub-Flavored Markdown document."""
    status_badge = "SAFE TO MIGRATE" if report.safe_to_migrate else "DO NOT MIGRATE — BREAKING RISKS DETECTED"
    breaking_count = sum(1 for d in report.raw_diffs if d.is_breaking_mechanically)
    critical_count = sum(1 for f in report.findings if f.severity == "critical")
    high_count = sum(1 for f in report.findings if f.severity == "high")
    medium_count = sum(1 for f in report.findings if f.severity == "medium")
    low_count = sum(1 for f in report.findings if f.severity == "low")

    lines: list[str] = [
        f"# Financial Schema Reconciliation Report: `{report.source_name}` → `{report.target_name}`",
        "",
        f"> **Migration Readiness:** **{status_badge}**",
        f"> **Detected Formats:** `{report.detected_formats[0]}` → `{report.detected_formats[1]}`",
        f"> **Findings:** {critical_count} Critical · {high_count} High · {medium_count} Medium · {low_count} Low  ",
        f"> **Mechanical Breaking Diffs:** {breaking_count} / {len(report.raw_diffs)} fields  ",
        f"> **Telemetry:** {report.total_tokens} tokens · {report.elapsed_seconds:.2f}s",
        "",
        "## Executive Summary",
        "",
        report.executive_summary,
        "",
    ]

    if not report.safe_to_migrate:
        lines.extend(
            [
                "## Breaking-Change Alerts",
                "",
            ]
        )
        for finding in report.findings:
            if finding.severity in ("critical", "high"):
                lines.append(
                    f"- **[{finding.severity.upper()}] {finding.title}** "
                    f"(`{finding.source_path or '—'}` → `{finding.target_path or '—'}`): "
                    f"{finding.financial_or_data_impact}"
                )
        lines.append("")

    lines.extend(
        [
            "## Semantic Findings & Field Mapping Guide",
            "",
            "| Severity | Category | Source Path | Target Path | Impact | Recommended Mapping Rule |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    if report.findings:
        for f in report.findings:
            lines.append(
                f"| **{f.severity.upper()}** | `{f.category}` | `{_md_escape(f.source_path)}` | "
                f"`{_md_escape(f.target_path)}` | {_md_escape(f.financial_or_data_impact)} | "
                f"{_md_escape(f.recommended_mapping_rule)} |"
            )
    else:
        lines.append("| LOW | `safe_addition` | — | — | No semantic issues detected. | No action required. |")

    lines.extend(
        [
            "",
            "## Deterministic Structural Diffs",
            "",
            "| Change Type | Source Path | Target Path | Old Spec | New Spec | Mechanically Breaking |",
            "| :--- | :--- | :--- | :--- | :--- | :---: |",
        ]
    )
    for d in report.raw_diffs:
        brk = "YES" if d.is_breaking_mechanically else "no"
        lines.append(
            f"| `{d.change_type}` | `{_md_escape(d.source_path)}` | `{_md_escape(d.target_path)}` | "
            f"`{_md_escape(d.old_spec)}` | `{_md_escape(d.new_spec)}` | {brk} |"
        )

    lines.extend(
        [
            "",
            "## Generated Batch Validator Summary",
            "",
            f"- Standalone Python 3.12+ stdlib-only validator generated ({len(report.generated_validator_code.splitlines())} lines).",
            "- Verified syntactically via `ast.parse` with a top-level `validate_record(record)` entry point.",
            "- Run against live batch files with:",
            "  ```bash",
            "  uv run python cli.py validate-batch validate_migration.py <target_data_file>",
            "  ```",
            "",
        ]
    )

    return "\n".join(lines)


def export_markdown(report: ReconciliationReport, out_path: Path) -> Path:
    """Write the Markdown reconciliation report to disk."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(report), encoding="utf-8")
    return out_path


def render_html(report: ReconciliationReport) -> str:
    """Render a standalone, self-contained HTML visual reconciliation diff view."""
    status_class = "badge-safe" if report.safe_to_migrate else "badge-critical"
    status_label = "SAFE TO MIGRATE" if report.safe_to_migrate else "BLOCKED — BREAKING RISKS"

    finding_rows = []
    for f in report.findings:
        sev = f.severity.lower()
        sev_cls = {
            "critical": "badge-critical",
            "high": "badge-high",
            "medium": "badge-medium",
            "low": "badge-safe",
        }.get(sev, "badge-medium")
        finding_rows.append(
            f"""<tr>
              <td><span class="badge {sev_cls}">{html.escape(f.severity.upper())}</span></td>
              <td><code>{html.escape(f.category)}</code></td>
              <td><code>{html.escape(f.source_path or '—')}</code></td>
              <td><code>{html.escape(f.target_path or '—')}</code></td>
              <td><strong>{html.escape(f.title)}</strong><div class="subtext">{html.escape(f.financial_or_data_impact)}</div></td>
              <td>{html.escape(f.recommended_mapping_rule)}</td>
            </tr>"""
        )

    diff_rows = []
    for d in report.raw_diffs:
        row_cls = "row-breaking" if d.is_breaking_mechanically else ("row-unchanged" if d.change_type == "unchanged" else "")
        badge_cls = "badge-critical" if d.is_breaking_mechanically else "badge-safe"
        badge_txt = "BREAKING" if d.is_breaking_mechanically else "SAFE"
        diff_rows.append(
            f"""<tr class="{row_cls}">
              <td><code>{html.escape(d.change_type)}</code></td>
              <td><code>{html.escape(d.source_path or '—')}</code></td>
              <td><code>{html.escape(d.old_spec)}</code></td>
              <td><code>{html.escape(d.target_path or '—')}</code></td>
              <td><code>{html.escape(d.new_spec)}</code></td>
              <td><span class="badge {badge_cls}">{badge_txt}</span></td>
            </tr>"""
        )

    escaped_code = html.escape(report.generated_validator_code)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Schema Reconciliation — {html.escape(report.source_name)} vs {html.escape(report.target_name)}</title>
<style>
  :root {{
    --bg: #0f172a;
    --panel: #1e293b;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --critical: #ef4444;
    --high: #f97316;
    --medium: #eab308;
    --safe: #22c55e;
    --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    padding: 2rem;
  }}
  .container {{ max-width: 1320px; margin: 0 auto; }}
  header {{
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 1rem; margin-bottom: 1.5rem;
    padding: 1.25rem 1.5rem; background: var(--panel);
    border: 1px solid var(--border); border-radius: 12px;
  }}
  h1 {{ margin: 0; font-size: 1.35rem; }}
  h2 {{ margin-top: 2rem; font-size: 1.15rem; color: var(--accent); }}
  .meta {{ color: var(--muted); font-size: 0.9rem; margin-top: 0.25rem; }}
  .summary {{
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; padding: 1.25rem 1.5rem; margin-bottom: 1.5rem;
  }}
  .badge {{
    display: inline-block; padding: 0.2rem 0.6rem; border-radius: 999px;
    font-size: 0.75rem; font-weight: 700; letter-spacing: 0.04em;
  }}
  .badge-critical {{ background: rgba(239,68,68,0.2); color: #fca5a5; border: 1px solid var(--critical); }}
  .badge-high {{ background: rgba(249,115,22,0.2); color: #fdba74; border: 1px solid var(--high); }}
  .badge-medium {{ background: rgba(234,179,8,0.2); color: #fde047; border: 1px solid var(--medium); }}
  .badge-safe {{ background: rgba(34,197,94,0.2); color: #86efac; border: 1px solid var(--safe); }}
  table {{
    width: 100%; border-collapse: collapse; background: var(--panel);
    border: 1px solid var(--border); border-radius: 12px; overflow: hidden;
    font-size: 0.88rem;
  }}
  th, td {{ padding: 0.75rem 0.9rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{ background: #162033; color: var(--muted); font-weight: 600; text-transform: uppercase; font-size: 0.75rem; }}
  tr.row-breaking {{ background: rgba(239,68,68,0.06); }}
  tr.row-unchanged {{ opacity: 0.65; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.84em; color: #cbd5e1; }}
  .subtext {{ color: var(--muted); margin-top: 0.2rem; font-size: 0.84rem; }}
  .code-header {{ display: flex; justify-content: space-between; align-items: center; margin-top: 2rem; margin-bottom: 0.5rem; }}
  button.copy-btn {{
    background: var(--accent); color: #0f172a; border: none; border-radius: 8px;
    padding: 0.45rem 0.9rem; font-weight: 600; cursor: pointer;
  }}
  pre {{
    background: #020617; border: 1px solid var(--border); border-radius: 12px;
    padding: 1.25rem; overflow-x: auto; font-size: 0.84rem;
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Financial Schema Reconciliation: {html.escape(report.source_name)} &rarr; {html.escape(report.target_name)}</h1>
      <div class="meta">Formats: <code>{html.escape(report.detected_formats[0])}</code> &rarr; <code>{html.escape(report.detected_formats[1])}</code> &middot; Tokens: {report.total_tokens} &middot; Elapsed: {report.elapsed_seconds:.2f}s</div>
    </div>
    <span class="badge {status_class}">{status_label}</span>
  </header>

  <section class="summary">
    <strong>Executive Summary</strong>
    <p>{html.escape(report.executive_summary)}</p>
  </section>

  <h2>Semantic Findings &amp; Mapping Rules</h2>
  <table>
    <thead>
      <tr>
        <th>Severity</th>
        <th>Category</th>
        <th>Source Path</th>
        <th>Target Path</th>
        <th>Impact</th>
        <th>Recommended Mapping Rule</th>
      </tr>
    </thead>
    <tbody>
      {"".join(finding_rows) or '<tr><td colspan="6">No semantic findings reported.</td></tr>'}
    </tbody>
  </table>

  <h2>Side-by-Side Deterministic Structural Diff</h2>
  <table>
    <thead>
      <tr>
        <th>Change</th>
        <th>Source Path</th>
        <th>Source Spec</th>
        <th>Target Path</th>
        <th>Target Spec</th>
        <th>Status</th>
      </tr>
    </thead>
    <tbody>
      {"".join(diff_rows)}
    </tbody>
  </table>

  <div class="code-header">
    <h2 style="margin:0;">Generated Python Batch Validator (<code>validate_migration.py</code>)</h2>
    <button class="copy-btn" onclick="copyValidator()">Copy Validator Script</button>
  </div>
  <pre><code id="validator-code">{escaped_code}</code></pre>
</div>
<script>
function copyValidator() {{
  const text = document.getElementById("validator-code").innerText;
  navigator.clipboard.writeText(text).then(() => {{
    const btn = document.querySelector(".copy-btn");
    btn.innerText = "Copied!";
    setTimeout(() => btn.innerText = "Copy Validator Script", 1800);
  }});
}}
</script>
</body>
</html>
"""


def export_html(report: ReconciliationReport, out_path: Path) -> Path:
    """Write the standalone HTML reconciliation diff view to disk."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(report), encoding="utf-8")
    return out_path


def export_validator(report: ReconciliationReport, out_path: Path) -> Path:
    """Write the AST-verified standalone Python validator script to disk."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report.generated_validator_code, encoding="utf-8")
    return out_path
