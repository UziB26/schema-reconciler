"""Lightweight FastAPI web UI and JSON API for financial schema reconciliation."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.analyzer import reconcile_schemas
from app.config import get_settings
from app.schemas import ReconciliationReport

app = FastAPI(
    title="Financial Data & Schema Reconciliation Diff Assistant",
    version="1.0.0",
    description="Deterministic multi-format schema differ with Spark by Elenjical semantic risk analysis and Python validator codegen.",
)


class ReconcileRequest(BaseModel):
    """Payload accepted by POST /api/reconcile."""

    source_text: str = Field(..., min_length=1)
    target_text: str = Field(..., min_length=1)
    source_name: str = Field(default="source_schema")
    target_name: str = Field(default="target_schema")
    mapping_hints: str | None = Field(default=None)


WORKBENCH_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Schema Reconciler Workbench</title>
<style>
  :root {
    --bg: #0b1120; --panel: #151f32; --border: #2a3954;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8;
    --critical: #ef4444; --high: #f97316; --medium: #eab308; --safe: #22c55e;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif;
    background: var(--bg); color: var(--text); padding: 1.5rem 2rem;
  }
  .wrap { max-width: 1400px; margin: 0 auto; }
  header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 1rem; margin-bottom: 1.25rem; }
  h1 { margin: 0; font-size: 1.4rem; }
  .subtitle { color: var(--muted); font-size: 0.9rem; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
  @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 1rem;
  }
  .pane-header { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; margin-bottom: 0.5rem; }
  input[type="text"], textarea {
    width: 100%; background: #090f1d; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 0.6rem 0.75rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem;
  }
  textarea { min-height: 240px; resize: vertical; }
  .controls { display: flex; gap: 0.75rem; align-items: center; margin: 1rem 0; flex-wrap: wrap; }
  button {
    background: var(--accent); color: #0b1120; border: none; border-radius: 8px;
    padding: 0.6rem 1.1rem; font-weight: 700; cursor: pointer; font-size: 0.9rem;
  }
  button.secondary { background: #26354f; color: var(--text); font-weight: 600; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .badge {
    display: inline-block; padding: 0.2rem 0.6rem; border-radius: 999px;
    font-size: 0.74rem; font-weight: 700;
  }
  .badge-critical { background: rgba(239,68,68,0.2); color: #fca5a5; border: 1px solid var(--critical); }
  .badge-high { background: rgba(249,115,22,0.2); color: #fdba74; border: 1px solid var(--high); }
  .badge-medium { background: rgba(234,179,8,0.2); color: #fde047; border: 1px solid var(--medium); }
  .badge-low, .badge-safe { background: rgba(34,197,94,0.2); color: #86efac; border: 1px solid var(--safe); }
  table { width: 100%; border-collapse: collapse; margin-top: 0.75rem; font-size: 0.85rem; }
  th, td { padding: 0.65rem 0.75rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
  th { color: var(--muted); text-transform: uppercase; font-size: 0.74rem; }
  pre {
    background: #050914; border: 1px solid var(--border); border-radius: 10px;
    padding: 1rem; overflow-x: auto; font-size: 0.82rem; max-height: 460px;
  }
  #error-box { display: none; background: rgba(239,68,68,0.15); border: 1px solid var(--critical); color: #fecaca; padding: 0.9rem 1rem; border-radius: 10px; margin-bottom: 1rem; }
  #results { display: none; margin-top: 1.5rem; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Financial Data &amp; Schema Reconciliation Workbench</h1>
      <div class="subtitle">Supports JSON Schema, JSON payloads, XML/XSD, CSV, SQL DDL, and FIX tag=value messages &middot; Powered by Spark by Elenjical</div>
    </div>
    <div>
      <button class="secondary" onclick="loadSample()">Load Sample SQL Migration</button>
    </div>
  </header>

  <div id="error-box"></div>

  <div class="grid">
    <div class="card">
      <div class="pane-header">
        <strong>Source Schema / Payload</strong>
        <input type="file" onchange="loadFile(event, 'source_text', 'source_name')" style="font-size:0.8rem;" />
      </div>
      <input type="text" id="source_name" value="source_v1.sql" placeholder="Source filename" style="margin-bottom:0.5rem;" />
      <textarea id="source_text" placeholder="Paste JSON Schema, JSON, XML/XSD, CSV, SQL DDL, or FIX message..."></textarea>
    </div>

    <div class="card">
      <div class="pane-header">
        <strong>Target Schema / Payload</strong>
        <input type="file" onchange="loadFile(event, 'target_text', 'target_name')" style="font-size:0.8rem;" />
      </div>
      <input type="text" id="target_name" value="target_v2.sql" placeholder="Target filename" style="margin-bottom:0.5rem;" />
      <textarea id="target_text" placeholder="Paste target JSON Schema, JSON, XML/XSD, CSV, SQL DDL, or FIX message..."></textarea>
    </div>
  </div>

  <div class="controls">
    <input type="text" id="mapping_hints" placeholder="Optional domain mapping hints (e.g., Murex MxML v3.1 to v3.2 FX trade export)" style="flex:1; min-width:280px;" />
    <button id="run-btn" onclick="runReconcile()">Reconcile Schemas</button>
  </div>

  <div id="results">
    <div class="card" style="margin-bottom:1rem;">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:0.5rem;">
        <div>
          <strong style="font-size:1.05rem;">Executive Summary</strong>
          <div id="meta-line" class="subtitle"></div>
        </div>
        <span id="readiness-badge" class="badge"></span>
      </div>
      <p id="exec-summary" style="margin-bottom:0;"></p>
    </div>

    <div class="card" style="margin-bottom:1rem;">
      <strong>Semantic Findings &amp; Mapping Rules</strong>
      <table>
        <thead>
          <tr><th>Severity</th><th>Category</th><th>Source</th><th>Target</th><th>Impact</th><th>Mapping Rule</th></tr>
        </thead>
        <tbody id="findings-body"></tbody>
      </table>
    </div>

    <div class="card" style="margin-bottom:1rem;">
      <strong>Deterministic Structural Diffs</strong>
      <table>
        <thead>
          <tr><th>Change</th><th>Source Path</th><th>Old Spec</th><th>Target Path</th><th>New Spec</th><th>Breaking</th></tr>
        </thead>
        <tbody id="diffs-body"></tbody>
      </table>
    </div>

    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:0.5rem;">
        <strong>Generated Standalone Python Validator (<code>validate_migration.py</code>)</strong>
        <button class="secondary" onclick="copyCode()">Copy Script</button>
      </div>
      <pre><code id="validator-code"></code></pre>
    </div>
  </div>
</div>

<script>
function loadFile(event, textareaId, nameId) {
  const file = event.target.files[0];
  if (!file) return;
  document.getElementById(nameId).value = file.name;
  const reader = new FileReader();
  reader.onload = e => { document.getElementById(textareaId).value = e.target.result; };
  reader.readAsText(file);
}

function loadSample() {
  document.getElementById("source_name").value = "fx_trades_v1.sql";
  document.getElementById("target_name").value = "fx_trades_v2.sql";
  document.getElementById("mapping_hints").value = "Treasury FX trade warehouse v1 to v2 migration";
  document.getElementById("source_text").value = `CREATE TABLE fx_trades (
  trade_id VARCHAR(36) NOT NULL,
  cpty_id VARCHAR(20) NOT NULL,
  fx_rate DECIMAL(18,6) NOT NULL,
  notional_amt DECIMAL(20,4) NOT NULL,
  settlement_ccy CHAR(3) NULL,
  trade_status VARCHAR(16) CHECK (trade_status IN ('NEW', 'AMENDED', 'CANCELLED'))
);`;
  document.getElementById("target_text").value = `CREATE TABLE fx_trades (
  trade_id VARCHAR(36) NOT NULL,
  counterparty_lei VARCHAR(20) NOT NULL,
  fx_rate DECIMAL(18,2) NOT NULL,
  notional_amt DECIMAL(20,4) NOT NULL,
  settlement_ccy CHAR(3) NOT NULL,
  trade_status VARCHAR(16) CHECK (trade_status IN ('NEW', 'CANCELLED')),
  desk_code VARCHAR(12) NULL
);`;
}

function esc(s) {
  return String(s ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
}

async function runReconcile() {
  const btn = document.getElementById("run-btn");
  const errBox = document.getElementById("error-box");
  errBox.style.display = "none";
  btn.disabled = true;
  btn.innerText = "Reconciling...";
  try {
    const res = await fetch("/api/reconcile", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        source_name: document.getElementById("source_name").value || "source",
        target_name: document.getElementById("target_name").value || "target",
        source_text: document.getElementById("source_text").value,
        target_text: document.getElementById("target_text").value,
        mapping_hints: document.getElementById("mapping_hints").value || null
      })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Reconciliation failed");
    renderReport(data);
  } catch (err) {
    errBox.innerText = err.message;
    errBox.style.display = "block";
  } finally {
    btn.disabled = false;
    btn.innerText = "Reconcile Schemas";
  }
}

function renderReport(r) {
  document.getElementById("results").style.display = "block";
  document.getElementById("exec-summary").innerText = r.executive_summary;
  document.getElementById("meta-line").innerText =
    `Formats: ${r.detected_formats[0]} -> ${r.detected_formats[1]} | Tokens: ${r.total_tokens} | Elapsed: ${r.elapsed_seconds}s`;
  const badge = document.getElementById("readiness-badge");
  badge.className = "badge " + (r.safe_to_migrate ? "badge-safe" : "badge-critical");
  badge.innerText = r.safe_to_migrate ? "SAFE TO MIGRATE" : "BLOCKED — BREAKING RISKS";

  document.getElementById("findings-body").innerHTML = (r.findings || []).map(f => `
    <tr>
      <td><span class="badge badge-${esc(f.severity)}">${esc(f.severity.toUpperCase())}</span></td>
      <td><code>${esc(f.category)}</code></td>
      <td><code>${esc(f.source_path)}</code></td>
      <td><code>${esc(f.target_path)}</code></td>
      <td><strong>${esc(f.title)}</strong><div class="subtitle">${esc(f.financial_or_data_impact)}</div></td>
      <td>${esc(f.recommended_mapping_rule)}</td>
    </tr>`).join("");

  document.getElementById("diffs-body").innerHTML = (r.raw_diffs || []).map(d => `
    <tr>
      <td><code>${esc(d.change_type)}</code></td>
      <td><code>${esc(d.source_path)}</code></td>
      <td><code>${esc(d.old_spec)}</code></td>
      <td><code>${esc(d.target_path)}</code></td>
      <td><code>${esc(d.new_spec)}</code></td>
      <td><span class="badge ${d.is_breaking_mechanically ? 'badge-critical' : 'badge-safe'}">${d.is_breaking_mechanically ? 'BREAKING' : 'SAFE'}</span></td>
    </tr>`).join("");

  document.getElementById("validator-code").innerText = r.generated_validator_code;
}

function copyCode() {
  navigator.clipboard.writeText(document.getElementById("validator-code").innerText);
}
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    """Serve the interactive two-pane schema reconciliation workbench."""
    return WORKBENCH_HTML


@app.get("/health")
async def health() -> dict[str, object]:
    """Return active LLM provider configuration metadata."""
    settings = get_settings()
    return {
        "status": "ok",
        "provider": settings.resolved_provider,
        "model": settings.resolved_model,
        "stream": settings.resolved_stream,
    }


@app.post("/api/reconcile", response_model=ReconciliationReport)
async def api_reconcile(payload: ReconcileRequest) -> ReconciliationReport:
    """Reconcile two pasted or uploaded schemas/payloads via Spark and return structured findings + validator."""
    settings = get_settings()
    try:
        return await reconcile_schemas(
            source_path=None,
            target_path=None,
            config=settings,
            mapping_hints=payload.mapping_hints,
            source_text=payload.source_text,
            target_text=payload.target_text,
            source_name=payload.source_name,
            target_name=payload.target_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Reconciliation failed: {exc}") from exc
