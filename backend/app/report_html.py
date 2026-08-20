"""Render agent-authored reports into self-contained, downloadable HTML.

The report agent hands us markdown plus optional chart specs (real series data it
gathered from CloudWatch/Grafana/New Relic). We inline everything — CSS, the chart
data, and the vendored ECharts bundle — so the file keeps working offline, attached
to an email, or years later. Print CSS makes browser Print -> PDF the export path.
"""
from __future__ import annotations

import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import markdown as _md

_ECHARTS_PATH = Path(__file__).parent / "assets" / "echarts.min.js"

REPORT_TYPES = ("incident", "health", "cost", "deep-dive")

_TYPE_LABELS = {
    "incident": "Incident / RCA",
    "health": "Fleet Health",
    "cost": "Cost / FinOps",
    "deep-dive": "Deep Dive",
}

# Fixed series palette (order matters; entities keep their color as charts filter).
_SERIES_COLORS = ["#2b3a8c", "#1f9d55", "#d9a441", "#d64545", "#7b5cd6", "#2a9d9f",
                  "#b4656f", "#8a8f3c"]

_CSS = """
* { box-sizing: border-box; }
body { margin: 0; background: #f7f7f5; color: #1a1a1a;
  font: 14px/1.6 ui-sans-serif, -apple-system, "Segoe UI", sans-serif; }
.page { max-width: 880px; margin: 0 auto; padding: 32px 28px 64px; }
header.rpt { border-bottom: 2px solid #2b3a8c; padding-bottom: 14px; margin-bottom: 24px; }
header.rpt h1 { font-size: 24px; margin: 0 0 6px; }
.meta { color: #666; font-size: 12.5px; display: flex; gap: 14px; flex-wrap: wrap; }
.chip { display: inline-block; padding: 2px 10px; border-radius: 12px; font-size: 12px;
  background: #eef1fb; color: #2b3a8c; font-weight: 600; }
h2 { font-size: 18px; margin: 28px 0 10px; border-bottom: 1px solid #e6e6e3; padding-bottom: 4px; }
h3 { font-size: 15px; margin: 20px 0 8px; }
p, li { max-width: 76ch; }
code { font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace;
  background: #efefec; padding: 1px 5px; border-radius: 4px; }
pre { background: #f0f0ec; border: 1px solid #e6e6e3; border-radius: 8px;
  padding: 12px; overflow-x: auto; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 13px;
  background: #fff; }
th, td { border: 1px solid #e6e6e3; padding: 6px 10px; text-align: left; }
th { background: #f0f0ec; }
blockquote { border-left: 3px solid #2b3a8c; margin: 12px 0; padding: 4px 14px;
  color: #555; background: #fff; }
.chart-block { background: #fff; border: 1px solid #e6e6e3; border-radius: 10px;
  padding: 14px; margin: 18px 0; page-break-inside: avoid; }
.chart-block h4 { margin: 0 0 4px; font-size: 14px; }
.chart-block .unit { color: #888; font-size: 12px; }
.chart { width: 100%; height: 320px; }
footer.rpt { margin-top: 40px; color: #999; font-size: 12px;
  border-top: 1px solid #e6e6e3; padding-top: 10px; }
@media print {
  @page { margin: 16mm; }
  body { background: #fff; }
  .page { max-width: none; padding: 0; }
  h2, .chart-block, table, blockquote { page-break-inside: avoid; }
}
"""

# One init per chart; ECharts falls back to a canvas snapshot when printed.
_CHART_JS = """
(function () {
  var specs = %s;
  var colors = %s;
  specs.forEach(function (s, i) {
    var el = document.getElementById("chart-" + i);
    if (!el) return;
    var chart = echarts.init(el, null, { renderer: "canvas" });
    var isPie = s.type === "pie";
    var series = (s.series || []).map(function (sr, j) {
      var base = {
        name: sr.name || ("series " + (j + 1)),
        type: isPie ? "pie" : (s.type === "area" ? "line" : s.type),
        data: sr.data,
        itemStyle: isPie ? undefined : { color: colors[j %% colors.length] },
        lineStyle: { width: 2 },
        symbolSize: 5,
        emphasis: { focus: "series" },
      };
      if (s.type === "area") base.areaStyle = { opacity: 0.12 };
      if (isPie) { base.radius = ["35%%", "68%%"]; base.label = { formatter: "{b}: {c} ({d}%%)" }; }
      return base;
    });
    var opt = {
      color: colors,
      tooltip: { trigger: isPie ? "item" : "axis", confine: true },
      legend: series.length > 1 || isPie ? { top: 0, type: "scroll" } : undefined,
      grid: isPie ? undefined : { left: 56, right: 20, top: series.length > 1 ? 34 : 16, bottom: 56 },
      xAxis: isPie ? undefined : { type: "category", data: s.x || [],
        axisLabel: { hideOverlap: true } },
      yAxis: isPie ? undefined : { type: "value", name: s.unit || "",
        splitLine: { lineStyle: { color: "#eee" } } },
      dataZoom: isPie ? undefined : [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }],
      series: series,
    };
    if (s.thresholds && !isPie) {
      opt.series[0].markLine = {
        symbol: "none",
        data: s.thresholds.map(function (t) {
          return { yAxis: t.value, label: { formatter: t.label || String(t.value) },
                   lineStyle: { color: "#d64545", type: "dashed" } };
        }),
      };
    }
    chart.setOption(opt);
    window.addEventListener("resize", function () { chart.resize(); });
  });
})();
"""


def _load_echarts() -> str:
    return _ECHARTS_PATH.read_text(encoding="utf-8")


def render_report(title: str, report_type: str, markdown_body: str,
                  charts: list[dict[str, Any]] | None = None,
                  meta: dict[str, str] | None = None) -> str:
    """Return a complete standalone HTML document for the report."""
    charts = charts or []
    meta = meta or {}
    rtype = report_type if report_type in REPORT_TYPES else "deep-dive"

    body_html = _md.markdown(markdown_body, extensions=["tables", "fenced_code"])

    chart_blocks = []
    for i, c in enumerate(charts):
        unit = f' <span class="unit">({html.escape(str(c["unit"]))})</span>' if c.get("unit") else ""
        chart_blocks.append(
            f'<div class="chart-block"><h4>{html.escape(str(c.get("title", f"Chart {i+1}")))}'
            f'{unit}</h4><div id="chart-{i}" class="chart"></div></div>')

    # The agent can place charts inline with {{chart:N}}; unreferenced charts are
    # appended after the prose so nothing it gathered gets dropped.
    placed: set[int] = set()
    for i, block in enumerate(chart_blocks):
        token_p = f"<p>{{{{chart:{i}}}}}</p>"
        token = f"{{{{chart:{i}}}}}"
        if token_p in body_html:
            body_html = body_html.replace(token_p, block)
            placed.add(i)
        elif token in body_html:
            body_html = body_html.replace(token, block)
            placed.add(i)
    charts_html = "\n".join(b for i, b in enumerate(chart_blocks) if i not in placed)

    # </script> inside JSON would terminate the tag; escape it.
    specs_json = json.dumps(charts, default=str).replace("</", "<\\/")
    chart_js = _CHART_JS % (specs_json, json.dumps(_SERIES_COLORS)) if charts else ""
    echarts_src = _load_echarts() if charts else ""

    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    meta_bits = "".join(
        f"<span>{html.escape(k)}: <b>{html.escape(str(v))}</b></span>" for k, v in meta.items())

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>{_CSS}</style>
</head><body><div class="page">
<header class="rpt">
  <span class="chip">{html.escape(_TYPE_LABELS[rtype])}</span>
  <h1>{html.escape(title)}</h1>
  <div class="meta"><span>Generated: <b>{generated}</b></span>{meta_bits}</div>
</header>
{body_html}
{charts_html and '<section id="charts"><h2>Charts</h2>' + charts_html + '</section>'}
<footer class="rpt">Generated by the SRE Copilot from live, read-only telemetry
(CloudWatch, Grafana/Prometheus, New Relic, AWS APIs). Interactive charts: hover for
values, drag or scroll to zoom. Use your browser's Print for a PDF copy.</footer>
</div>
<script>{echarts_src}</script>
<script>{chart_js}</script>
</body></html>"""


def reports_dir() -> Path:
    d = Path(os.getenv("SRE_REPORTS_DIR", os.path.expanduser("~/.sre-copilot/reports")))
    d.mkdir(parents=True, exist_ok=True)
    return d
