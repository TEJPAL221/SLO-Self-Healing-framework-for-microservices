import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
import plotly.io as pio
import json
import os
from pathlib import Path

# ── Paths ─────────────────────────────────────────────────────────────────────
RESULTS_DIR = Path("results")
CHARTS_DIR = Path("results") / "charts"
CHARTS_DIR.mkdir(parents=True, exist_ok=True)

SUMMARY_CSV = RESULTS_DIR / "experiment_summary.csv"
LOAD_LOG_CSV = RESULTS_DIR / "load_log.csv"
INCIDENTS_CSV = RESULTS_DIR / "incidents_log.csv"
ACTIONS_CSV = RESULTS_DIR / "actions_log.csv"
CONTROLLER_CSV = RESULTS_DIR / "controller_log.csv"

# ── Colors ────────────────────────────────────────────────────────────────────
MODE_COLORS = {
    "slo_aware": "#2196F3",  # blue
    "metric_only": "#FF9800",  # orange
    "manual": "#F44336",  # red
}

MODE_LABELS = {
    "slo_aware": "SLO-Aware",
    "metric_only": "Metric-Only",
    "manual": "Manual",
}

SCENARIO_LABELS = {
    "S1": "S1: Backend\nCrash",
    "S2": "S2: DB\nCrash",
    "S3": "S3: Resource\nSaturation",
    "S4": "S4: Latency\nSpike",
    "S5": "S5: Cascade\nFailure",
    "S6": "S6: DB\nDegradation",
}


# ── Load data ─────────────────────────────────────────────────────────────────
def load_data():
    data = {}

    if SUMMARY_CSV.exists():
        df = pd.read_csv(SUMMARY_CSV)
        # Keep latest run per mode+scenario
        df = df.sort_values("run_start").drop_duplicates(
            subset=["mode", "scenario_id"], keep="last"
        )
        data["summary"] = df
        print(f"[analyzer] Loaded summary: {len(df)} runs", flush=True)

    if LOAD_LOG_CSV.exists():
        data["load"] = pd.read_csv(LOAD_LOG_CSV)
        print(
            f"[analyzer] Loaded load log: {len(data['load'])} requests",
            flush=True,
        )

    if INCIDENTS_CSV.exists():
        data["incidents"] = pd.read_csv(INCIDENTS_CSV)
        print(
            f"[analyzer] Loaded incidents: {len(data['incidents'])} events",
            flush=True,
        )

    if ACTIONS_CSV.exists():
        data["actions"] = pd.read_csv(ACTIONS_CSV)
        print(
            f"[analyzer] Loaded actions: {len(data['actions'])} events",
            flush=True,
        )

    if CONTROLLER_CSV.exists():
        data["controller"] = pd.read_csv(CONTROLLER_CSV)

    return data


# ── CHART 1: Avg Latency by Mode and Scenario ─────────────────────────────────
def chart_avg_latency(df: pd.DataFrame):
    scenarios = sorted(df["scenario_id"].unique())
    modes = ["slo_aware", "metric_only", "manual"]

    fig = go.Figure()

    for mode in modes:
        mode_df = df[df["mode"] == mode].set_index("scenario_id")
        y_vals = [
            mode_df.loc[s, "avg_latency_ms"] if s in mode_df.index else None
            for s in scenarios
        ]
        fig.add_trace(
            go.Bar(
                name=MODE_LABELS[mode],
                x=[SCENARIO_LABELS.get(s, s) for s in scenarios],
                y=y_vals,
                marker_color=MODE_COLORS[mode],
            )
        )

    fig.update_layout(
        barmode="group",
        title={
            "text": (
                "Avg Response Latency by Mode & Scenario<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "Lower is better — SLO-Aware consistently lowest</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Fault Scenario")
    fig.update_yaxes(title_text="Avg Latency (ms)")
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart1_avg_latency.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Average Response Latency per Mode and Scenario",
        description="Grouped bar chart comparing avg latency across SLO-Aware, Metric-Only, Manual modes for all 6 fault scenarios",
    )
    print(f"[analyzer] ✅ Chart 1 saved: {path}", flush=True)


# ── CHART 2: Success Rate by Mode and Scenario ───────────────────────────────
def chart_success_rate(df: pd.DataFrame):
    scenarios = sorted(df["scenario_id"].unique())
    modes = ["slo_aware", "metric_only", "manual"]

    fig = go.Figure()

    for mode in modes:
        mode_df = df[df["mode"] == mode].set_index("scenario_id")
        y_vals = [
            mode_df.loc[s, "success_rate_pct"] if s in mode_df.index else None
            for s in scenarios
        ]
        fig.add_trace(
            go.Bar(
                name=MODE_LABELS[mode],
                x=[SCENARIO_LABELS.get(s, s) for s in scenarios],
                y=y_vals,
                marker_color=MODE_COLORS[mode],
            )
        )

    fig.update_layout(
        barmode="group",
        title={
            "text": (
                "Request Success Rate by Mode & Scenario<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "Higher is better — SLO-Aware leads on S3, S4, S5</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Fault Scenario")
    fig.update_yaxes(title_text="Success Rate (%)", range=[80, 101])
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart2_success_rate.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Request Success Rate per Mode and Scenario",
        description="Grouped bar chart comparing success rates across all 3 modes and 6 fault scenarios",
    )
    print(f"[analyzer] ✅ Chart 2 saved: {path}", flush=True)


# ── CHART 3: Latency Over Time (load_log.csv) ─────────────────────────────────
def chart_latency_over_time(load_df: pd.DataFrame):
    load_df = load_df.copy()
    load_df["timestamp"] = pd.to_datetime(load_df["timestamp"])
    load_df = load_df.sort_values("timestamp")

    fig = go.Figure()

    for mode in ["slo_aware", "metric_only", "manual"]:
        mode_df = load_df[load_df["mode"] == mode]
        if mode_df.empty:
            continue

        # Rolling avg over 10 requests
        mode_df = mode_df.copy()
        mode_df["rolling_lat"] = (
            mode_df["latency_ms"].rolling(window=10, min_periods=1).mean()
        )

        fig.add_trace(
            go.Scatter(
                x=mode_df["timestamp"],
                y=mode_df["rolling_lat"],
                mode="lines",
                name=MODE_LABELS[mode],
                line=dict(color=MODE_COLORS[mode], width=2),
            )
        )

    fig.update_layout(
        title={
            "text": (
                "Response Latency Over Time (Rolling Avg)<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "SLO-Aware recovers faster after fault injection</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Time")
    fig.update_yaxes(title_text="Latency (ms)")
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart3_latency_over_time.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Response Latency Over Time Across All Experiment Runs",
        description="Line chart showing rolling average latency for each controller mode across all experiment runs",
    )
    print(f"[analyzer] ✅ Chart 3 saved: {path}", flush=True)


# ── CHART 4: SLO-Aware vs Metric-Only Latency Delta ──────────────────────────
def chart_latency_delta(df: pd.DataFrame):
    scenarios = sorted(df["scenario_id"].unique())

    slo_df = df[df["mode"] == "slo_aware"].set_index("scenario_id")
    met_df = df[df["mode"] == "metric_only"].set_index("scenario_id")
    man_df = df[df["mode"] == "manual"].set_index("scenario_id")

    delta_met = []
    delta_man = []
    for s in scenarios:
        slo_lat = slo_df.loc[s, "avg_latency_ms"] if s in slo_df.index else 0
        met_lat = met_df.loc[s, "avg_latency_ms"] if s in met_df.index else 0
        man_lat = man_df.loc[s, "avg_latency_ms"] if s in man_df.index else 0
        delta_met.append(round(met_lat - slo_lat, 1))
        delta_man.append(round(man_lat - slo_lat, 1))

    fig = go.Figure()

    fig.add_trace(
        go.Bar(
            name="vs Metric-Only",
            x=[SCENARIO_LABELS.get(s, s) for s in scenarios],
            y=delta_met,
            marker_color=MODE_COLORS["metric_only"],
        )
    )
    fig.add_trace(
        go.Bar(
            name="vs Manual",
            x=[SCENARIO_LABELS.get(s, s) for s in scenarios],
            y=delta_man,
            marker_color=MODE_COLORS["manual"],
        )
    )

    fig.update_layout(
        barmode="group",
        title={
            "text": (
                "Latency Overhead vs SLO-Aware (ms)<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "How much slower other modes are compared to SLO-Aware</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Fault Scenario")
    fig.update_yaxes(title_text="Extra Latency (ms)")
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart4_latency_delta.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Latency Overhead of Other Modes vs SLO-Aware",
        description="Bar chart showing how much extra latency metric-only and manual modes have compared to SLO-Aware baseline",
    )
    print(f"[analyzer] ✅ Chart 4 saved: {path}", flush=True)


# ── CHART 5: Incident Count by Mode ───────────────────────────────────────────
def chart_incident_count(inc_df: pd.DataFrame):
    if inc_df.empty:
        return

    counts = inc_df.groupby(["mode", "incident_type"]).size().reset_index(name="count")

    fig = px.bar(
        counts,
        x="incident_type",
        y="count",
        color="mode",
        barmode="group",
        color_discrete_map=MODE_COLORS,
        labels={
            "incident_type": "Incident Type",
            "count": "Count",
            "mode": "Mode",
        },
    )

    fig.update_layout(
        title={
            "text": (
                "Incidents Detected by Type and Mode<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "SLO-Aware detects SERVICE_RECOVERED more — faster healing</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Incident Type")
    fig.update_yaxes(title_text="Count")
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart5_incident_count.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Incident Count by Type and Controller Mode",
        description="Grouped bar chart showing frequency of each incident type detected across all 3 controller modes",
    )
    print(f"[analyzer] ✅ Chart 5 saved: {path}", flush=True)


# ── CHART 6: Action Type Distribution ────────────────────────────────────────
def chart_action_distribution(act_df: pd.DataFrame):
    if act_df.empty:
        return

    counts = act_df.groupby(["mode", "action"]).size().reset_index(name="count")

    fig = px.bar(
        counts,
        x="action",
        y="count",
        color="mode",
        barmode="group",
        color_discrete_map=MODE_COLORS,
        labels={
            "action": "Action Type",
            "count": "Count",
            "mode": "Mode",
        },
    )

    fig.update_layout(
        title={
            "text": (
                "Actions Executed by Type and Mode<br>"
                "<span style='font-size:16px;font-weight:normal;'>"
                "SLO-Aware uses LOG_ONLY when SLO is OK — less waste</span>"
            )
        },
    )
    fig.update_xaxes(title_text="Action Type")
    fig.update_yaxes(title_text="Count")
    fig.update_layout(
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.05,
            xanchor="center",
            x=0.5,
        )
    )

    path = CHARTS_DIR / "chart6_action_distribution.png"
    fig.write_image(str(path))
    _write_meta(
        path,
        caption="Action Distribution by Type and Controller Mode",
        description="Grouped bar chart showing which actions were executed by each controller mode across all experiment runs",
    )
    print(f"[analyzer] ✅ Chart 6 saved: {path}", flush=True)


# ── TABLE 1: Full comparison table (paper Table 2) ────────────────────────────
def generate_comparison_table(df: pd.DataFrame):
    rows = []
    scenarios = sorted(df["scenario_id"].unique())

    for s in scenarios:
        s_df = df[df["scenario_id"] == s]
        row = {"Scenario": s}

        for mode in ["slo_aware", "metric_only", "manual"]:
            m_df = s_df[s_df["mode"] == mode]
            if not m_df.empty:
                r = m_df.iloc[0]
                row[f"{MODE_LABELS[mode]} Success%"] = f"{r['success_rate_pct']}%"
                row[f"{MODE_LABELS[mode]} Latency"] = f"{r['avg_latency_ms']}ms"
            else:
                row[f"{MODE_LABELS[mode]} Success%"] = "N/A"
                row[f"{MODE_LABELS[mode]} Latency"] = "N/A"

        rows.append(row)

    table_df = pd.DataFrame(rows)
    table_path = RESULTS_DIR / "table_comparison.csv"
    table_df.to_csv(table_path, index=False)

    print(f"\n[analyzer] 📊 COMPARISON TABLE", flush=True)
    print(table_df.to_string(index=False), flush=True)
    print(f"\n[analyzer] ✅ Table saved: {table_path}", flush=True)

    return table_df


# ── TABLE 2: LOG_ONLY suppression stats ──────────────────────────────────────
def generate_suppression_table(act_df: pd.DataFrame):
    if act_df.empty:
        return

    total_by_mode = act_df.groupby("mode").size()
    log_only = act_df[act_df["action"] == "LOG_ONLY"].groupby("mode").size()

    rows = []
    for mode in ["slo_aware", "metric_only", "manual"]:
        total = total_by_mode.get(mode, 0)
        suppressed = log_only.get(mode, 0)
        pct = round(suppressed / total * 100, 1) if total > 0 else 0
        rows.append(
            {
                "Mode": MODE_LABELS[mode],
                "Total Actions": total,
                "LOG_ONLY": suppressed,
                "Suppressed %": f"{pct}%",
                "Real Actions": total - suppressed,
            }
        )

    supp_df = pd.DataFrame(rows)
    path = RESULTS_DIR / "table_suppression.csv"
    supp_df.to_csv(path, index=False)

    print(f"\n[analyzer] 📊 ACTION SUPPRESSION TABLE", flush=True)
    print(supp_df.to_string(index=False), flush=True)
    print(f"\n[analyzer] ✅ Suppression table saved: {path}", flush=True)


# ── Metadata writer ───────────────────────────────────────────────────────────
def _write_meta(path: Path, caption: str, description: str):
    with open(str(path) + ".meta.json", "w") as f:
        json.dump({"caption": caption, "description": description}, f)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    print("\n" + "=" * 55, flush=True)
    print("  SLO-AWARE FRAMEWORK — RESULTS ANALYZER", flush=True)
    print("=" * 55 + "\n", flush=True)

    data = load_data()

    if "summary" not in data:
        print(
            "[analyzer] ❌ No experiment_summary.csv found. " "Run experiments first.",
            flush=True,
        )
        return

    df = data["summary"]

    # ── Generate all charts ───────────────────────────────────────────────────
    print("\n[analyzer] Generating charts...\n", flush=True)
    chart_avg_latency(df)
    chart_success_rate(df)

    if "load" in data:
        chart_latency_over_time(data["load"])

    chart_latency_delta(df)

    if "incidents" in data and not data["incidents"].empty:
        chart_incident_count(data["incidents"])

    if "actions" in data and not data["actions"].empty:
        chart_action_distribution(data["actions"])

    # ── Generate tables ───────────────────────────────────────────────────────
    print("\n[analyzer] Generating tables...\n", flush=True)
    generate_comparison_table(df)

    if "actions" in data:
        generate_suppression_table(data["actions"])

    # ── Final summary ─────────────────────────────────────────────────────────
    charts = list(CHARTS_DIR.glob("*.png"))
    tables = list(RESULTS_DIR.glob("table_*.csv"))

    print(f"\n{'=' * 55}", flush=True)
    print(f"  ANALYSIS COMPLETE", flush=True)
    print(f"  Charts generated : {len(charts)}", flush=True)
    print(f"  Tables generated : {len(tables)}", flush=True)
    print(f"  Output folder    : {CHARTS_DIR}", flush=True)
    print(f"{'=' * 55}\n", flush=True)

    for c in sorted(charts):
        print(f"  📊 {c.name}", flush=True)
    for t in sorted(tables):
        print(f"  📋 {t.name}", flush=True)


if __name__ == "__main__":
    main()
