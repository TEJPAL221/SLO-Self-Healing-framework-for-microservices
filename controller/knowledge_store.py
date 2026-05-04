import os
import csv
import time
from pathlib import Path
from models import (
    KnowledgeEvent,
    EventType,
    MetricSnapshot,
    ServiceSLOState,
    Incident,
    ActionPlan,
    ActionResult,
    ControllerMode,
    SLOState,
    IncidentType,
)

# ── Results directory ─────────────────────────────────────────────────────────
RESULTS_DIR = Path(os.getenv("RESULTS_DIR", "/app/results"))
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

# ── CSV file paths ─────────────────────────────────────────────────────────────
CONTROLLER_LOG_CSV = RESULTS_DIR / "controller_log.csv"
METRICS_LOG_CSV = RESULTS_DIR / "metrics_log.csv"
INCIDENTS_LOG_CSV = RESULTS_DIR / "incidents_log.csv"
ACTIONS_LOG_CSV = RESULTS_DIR / "actions_log.csv"

# ── CSV headers ───────────────────────────────────────────────────────────────
CONTROLLER_LOG_HEADERS = [
    "timestamp",
    "event_type",
    "service_id",
    "mode",
    "incident_id",
    "incident_type",
    "slo_state",
    "priority",
    "p95_latency_ms",
    "error_rate_pct",
    "availability_pct",
    "action",
    "action_target",
    "action_success",
    "description",
]

METRICS_LOG_HEADERS = [
    "timestamp",
    "service_id",
    "latency_ms",
    "success",
    "status_code",
    "active_requests",
    "max_concurrency",
    "db_reachable",
    "backend_reachable",
    "slow_mode",
]

INCIDENTS_LOG_HEADERS = [
    "timestamp",
    "incident_id",
    "service_id",
    "incident_type",
    "slo_state",
    "priority",
    "tier",
    "description",
    "affected_services",
    "repeat_count",
    "mode",
]

ACTIONS_LOG_HEADERS = [
    "timestamp",
    "incident_id",
    "action",
    "target",
    "start_time",
    "end_time",
    "duration_ms",
    "success",
    "result_msg",
    "mode",
]

# ── Current experiment mode ───────────────────────────────────────────────────
_current_mode: ControllerMode = ControllerMode.SLO_AWARE

# ── Incident timing tracker (for MTTD + MTTR) ─────────────────────────────────
_incident_start_times: dict[str, float] = {}  # incident_id → detection_time
_slo_violation_times: dict[str, float] = {}  # service_id  → violation start time


# ── Init CSVs ─────────────────────────────────────────────────────────────────
def init_csv_files(mode: ControllerMode):
    """
    Creates all CSV files with headers if they don't exist.
    Called once at controller startup.
    Appends if files already exist (supports multiple experiment runs).
    """
    global _current_mode
    _current_mode = mode

    _ensure_csv(CONTROLLER_LOG_CSV, CONTROLLER_LOG_HEADERS)
    _ensure_csv(METRICS_LOG_CSV, METRICS_LOG_HEADERS)
    _ensure_csv(INCIDENTS_LOG_CSV, INCIDENTS_LOG_HEADERS)
    _ensure_csv(ACTIONS_LOG_CSV, ACTIONS_LOG_HEADERS)

    print(
        f"[knowledge_store] CSV files ready in {RESULTS_DIR} " f"(mode={mode.value})",
        flush=True,
    )


def _ensure_csv(path: Path, headers: list[str]):
    """Creates CSV with headers if file does not exist."""
    if not path.exists():
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=headers)
            writer.writeheader()


# ── Log raw metric snapshot ───────────────────────────────────────────────────
def log_metric(snapshot: MetricSnapshot):
    """
    Logs one MetricSnapshot to metrics_log.csv.
    Called every poll cycle by controller/main.py.
    This is the raw time-series data used for p95, error rate graphs.
    """
    _append_row(
        METRICS_LOG_CSV,
        METRICS_LOG_HEADERS,
        {
            "timestamp": _fmt_time(snapshot.timestamp),
            "service_id": snapshot.service_id,
            "latency_ms": snapshot.latency_ms,
            "success": snapshot.success,
            "status_code": snapshot.status_code,
            "active_requests": snapshot.active_requests,
            "max_concurrency": snapshot.max_concurrency,
            "db_reachable": snapshot.db_reachable,
            "backend_reachable": snapshot.backend_reachable,
            "slow_mode": snapshot.slow_mode,
        },
    )


# ── Log SLO state change ──────────────────────────────────────────────────────
def log_slo_state_change(state: ServiceSLOState):
    """
    Logs SLO state change to controller_log.csv.
    Called when slo_state changes (OK → AT_RISK → VIOLATED or back).
    Records violation start time for MTTD calculation.
    """
    # Track violation start time
    if state.slo_state == SLOState.VIOLATED:
        if state.service_id not in _slo_violation_times:
            _slo_violation_times[state.service_id] = state.timestamp

    elif state.slo_state == SLOState.OK:
        _slo_violation_times.pop(state.service_id, None)

    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(state.timestamp),
            "event_type": EventType.SLO_STATE_CHANGED.value,
            "service_id": state.service_id,
            "mode": _current_mode.value,
            "slo_state": state.slo_state.value,
            "priority": state.priority.value,
            "p95_latency_ms": state.p95_latency_ms,
            "error_rate_pct": state.error_rate_pct,
            "availability_pct": state.availability_pct,
            "description": (
                f"SLO state changed to {state.slo_state.value}. "
                f"Violations: {state.violations}"
            ),
        },
    )


# ── Log incident detected ─────────────────────────────────────────────────────
def log_incident(incident: Incident):
    """
    Logs detected incident to incidents_log.csv + controller_log.csv.
    Records detection_time for MTTD calculation.
    MTTD = incident.detection_time - _slo_violation_times[service_id]
    """
    _incident_start_times[incident.incident_id] = incident.detection_time

    # incidents_log.csv
    _append_row(
        INCIDENTS_LOG_CSV,
        INCIDENTS_LOG_HEADERS,
        {
            "timestamp": _fmt_time(incident.detection_time),
            "incident_id": incident.incident_id,
            "service_id": incident.service_id,
            "incident_type": incident.incident_type.value,
            "slo_state": incident.slo_state.value,
            "priority": incident.priority.value,
            "tier": incident.tier,
            "description": incident.description,
            "affected_services": "|".join(incident.affected_services),
            "repeat_count": incident.repeat_count,
            "mode": _current_mode.value,
        },
    )

    # controller_log.csv
    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(incident.detection_time),
            "event_type": EventType.INCIDENT_DETECTED.value,
            "service_id": incident.service_id,
            "mode": _current_mode.value,
            "incident_id": incident.incident_id,
            "incident_type": incident.incident_type.value,
            "slo_state": incident.slo_state.value,
            "priority": incident.priority.value,
            "description": incident.description,
        },
    )


# ── Log action plan ───────────────────────────────────────────────────────────
def log_action_plan(plan: ActionPlan):
    """
    Logs planned actions to controller_log.csv.
    Recorded before execution so we can see planned vs executed.
    """
    actions_str = ", ".join(f"{a.action.value}→{a.target}" for a in plan.actions)

    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(plan.timestamp),
            "event_type": EventType.ACTION_PLANNED.value,
            "service_id": plan.service_id,
            "mode": plan.mode.value,
            "incident_id": plan.incident_id,
            "description": f"Policy {plan.policy_id}: {plan.reasoning}",
            "action": actions_str,
        },
    )


# ── Log action result ─────────────────────────────────────────────────────────
def log_action_result(result: ActionResult):
    """
    Logs action execution result to actions_log.csv + controller_log.csv.
    duration_ms = end_time - start_time = execution time of action.
    """
    duration_ms = (
        round((result.end_time - result.start_time) * 1000, 2) if result.end_time else 0
    )

    event_type = (
        EventType.ACTION_EXECUTED if result.success else EventType.ACTION_FAILED
    )

    # actions_log.csv
    _append_row(
        ACTIONS_LOG_CSV,
        ACTIONS_LOG_HEADERS,
        {
            "timestamp": _fmt_time(result.start_time),
            "incident_id": result.incident_id,
            "action": result.action.value,
            "target": result.target,
            "start_time": _fmt_time(result.start_time),
            "end_time": _fmt_time(result.end_time) if result.end_time else "",
            "duration_ms": duration_ms,
            "success": result.success,
            "result_msg": result.result_msg,
            "mode": result.mode.value,
        },
    )

    # controller_log.csv
    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(result.start_time),
            "event_type": event_type.value,
            "service_id": result.target,
            "mode": result.mode.value,
            "incident_id": result.incident_id,
            "action": result.action.value,
            "action_target": result.target,
            "action_success": result.success,
            "description": result.result_msg,
        },
    )


# ── Log SLO restored ──────────────────────────────────────────────────────────
def log_slo_restored(service_id: str, state: ServiceSLOState):
    """
    Logs SLO restoration event.
    Records recovery_time for MTTR calculation.
    MTTR = recovery_time - incident detection_time
    """
    recovery_time = time.time()

    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(recovery_time),
            "event_type": EventType.SLO_RESTORED.value,
            "service_id": service_id,
            "mode": _current_mode.value,
            "slo_state": SLOState.OK.value,
            "p95_latency_ms": state.p95_latency_ms,
            "error_rate_pct": state.error_rate_pct,
            "availability_pct": state.availability_pct,
            "description": (
                f"SLO restored for {service_id}. "
                f"p95={state.p95_latency_ms:.1f}ms, "
                f"avail={state.availability_pct:.1f}%"
            ),
        },
    )


# ── Compute MTTD ──────────────────────────────────────────────────────────────
def compute_mttd(service_id: str, incident_id: str) -> float | None:
    """
    Computes Mean Time To Detect for one incident.
    MTTD = detection_time - slo_violation_start_time
    Returns seconds. Used in results_analyzer.py for paper Table 2.
    """
    detection_time = _incident_start_times.get(incident_id)
    violation_time = _slo_violation_times.get(service_id)

    if detection_time and violation_time:
        return round(detection_time - violation_time, 2)
    return None


# ── Clear for new experiment run ──────────────────────────────────────────────
def reset_knowledge_store(mode: ControllerMode):
    """
    Creates fresh CSV files for new experiment run.
    Adds run separator row to distinguish runs.
    Called by experiment_runner.py before each run.
    """
    global _current_mode
    _current_mode = mode
    _incident_start_times.clear()
    _slo_violation_times.clear()

    # Write separator row to controller_log
    _append_row(
        CONTROLLER_LOG_CSV,
        CONTROLLER_LOG_HEADERS,
        {
            "timestamp": _fmt_time(time.time()),
            "event_type": "EXPERIMENT_START",
            "mode": mode.value,
            "service_id": "system",
            "description": f"=== NEW EXPERIMENT RUN mode={mode.value} ===",
        },
    )

    print(
        f"[knowledge_store] New experiment run started " f"(mode={mode.value})",
        flush=True,
    )


# ── Internal helpers ──────────────────────────────────────────────────────────
def _append_row(path: Path, headers: list[str], row: dict):
    """Appends one row to a CSV file safely."""
    try:
        with open(path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
            writer.writerow(row)
    except Exception as e:
        print(f"[knowledge_store] ⚠️ CSV write error {path.name}: {e}", flush=True)


def _fmt_time(ts: float | None) -> str:
    """Formats unix timestamp to readable string."""
    if ts is None:
        return ""
    import datetime

    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
