import yaml
import os
import time
from models import MetricSnapshot, ServiceSLOState, SLOState, ServicePriority
from metrics import (
    get_metrics_window,
    compute_p95_latency,
    compute_error_rate,
    compute_availability,
)

# ── Load services config once at startup ──────────────────────────────────────
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config", "services.yaml")


def _load_services_config() -> dict:
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


_services_config: dict = _load_services_config()

# ── Track previous SLO states for change detection ────────────────────────────
_previous_slo_states: dict[str, SLOState] = {}


# ── Compute SLO state for one service ─────────────────────────────────────────
def compute_service_slo_state(service_id: str) -> ServiceSLOState | None:
    """
    Computes SLO state for a single service from its rolling metrics window.

    Logic:
    1. Get metrics window (last 30s of snapshots)
    2. Compute p95 latency, error rate, availability
    3. Compare against SLO targets from services.yaml
    4. Label as VIOLATED → AT_RISK → OK in that priority order

    Returns None if no metrics available yet.
    """
    # Get service config
    service_cfg = _services_config.get("services", {})
    if isinstance(service_cfg, list):
        cfg = next(
            (
                s
                for s in service_cfg
                if s.get("service_id") == service_id
                or list(_services_config["services"].keys())[0] == service_id
            ),
            None,
        )
        # handle list format
        svc = None
        for s in service_cfg:
            if isinstance(s, dict):
                key = list(s.keys())[0] if len(s) == 1 else service_id
                if key == service_id:
                    svc = s[key] if key in s else s
                    break
    else:
        svc = service_cfg.get(service_id)

    if not svc:
        print(f"[slo_calculator] ⚠️ No config found for {service_id}", flush=True)
        return None

    # Get rolling metrics window
    window = get_metrics_window(service_id)
    if not window:
        return None

    # Compute metrics
    p95_latency = compute_p95_latency(window)
    error_rate = compute_error_rate(window)
    availability = compute_availability(window)

    # Load SLO targets
    slo_cfg = svc.get("slo", {})
    slo_max_latency = slo_cfg.get("max_p95_latency_ms", 500)
    slo_max_error = slo_cfg.get("max_error_rate_pct", 5.0)
    slo_min_avail = slo_cfg.get("min_availability_pct", 99.0)

    # Load AT_RISK thresholds
    risk_cfg = svc.get("at_risk_thresholds", {})
    risk_latency = risk_cfg.get("latency_ms", slo_max_latency * 0.85)
    risk_error = risk_cfg.get("error_rate_pct", slo_max_error * 0.75)

    # Determine violations
    violations = []
    if p95_latency > slo_max_latency:
        violations.append("latency_violation")
    if error_rate > slo_max_error:
        violations.append("error_rate_violation")
    if availability < slo_min_avail:
        violations.append("availability_violation")

    # Determine AT_RISK conditions
    at_risk_flags = []
    if p95_latency > risk_latency:
        at_risk_flags.append("latency_at_risk")
    if error_rate > risk_error:
        at_risk_flags.append("error_rate_at_risk")

    # ── SLO State Decision Logic ───────────────────────────────────────────────
    # VIOLATED takes highest priority
    if violations:
        slo_state = SLOState.VIOLATED
    elif at_risk_flags:
        slo_state = SLOState.AT_RISK
    else:
        slo_state = SLOState.OK

    # Track previous state
    previous_state = _previous_slo_states.get(service_id)
    _previous_slo_states[service_id] = slo_state

    # Load priority and tier
    priority_str = svc.get("priority", "important")
    tier = svc.get("tier", 2)

    try:
        priority = ServicePriority(priority_str)
    except ValueError:
        priority = ServicePriority.IMPORTANT

    return ServiceSLOState(
        service_id=service_id,
        priority=priority,
        tier=tier,
        slo_state=slo_state,
        timestamp=time.time(),
        p95_latency_ms=p95_latency,
        error_rate_pct=error_rate,
        availability_pct=availability,
        slo_max_latency_ms=slo_max_latency,
        slo_max_error_rate=slo_max_error,
        slo_min_availability=slo_min_avail,
        violations=violations,
        previous_slo_state=previous_state,
    )


# ── Compute SLO states for ALL services ───────────────────────────────────────
def compute_all_slo_states() -> dict[str, ServiceSLOState]:
    """
    Computes SLO state for all 3 services.
    Called by controller/main.py every poll cycle.
    Returns dict of service_id → ServiceSLOState.
    Only includes services that have metrics data.
    """
    service_ids = ["frontend-service", "backend-service", "db-service"]
    results = {}

    for service_id in service_ids:
        state = compute_service_slo_state(service_id)
        if state:
            results[service_id] = state

    return results


# ── Check if SLO state changed ────────────────────────────────────────────────
def slo_state_changed(service_id: str, new_state: SLOState) -> bool:
    """
    Returns True if SLO state changed since last poll.
    Used by knowledge_store to log SLO_STATE_CHANGED events.
    Helps track exact moment SLO was violated → for MTTD paper metric.
    """
    previous = _previous_slo_states.get(service_id)
    return previous != new_state


# ── Check if service just recovered ──────────────────────────────────────────
def is_recovered(service_id: str, new_state: SLOState) -> bool:
    """
    Returns True if service just went from VIOLATED/AT_RISK → OK.
    Used by incident_detector to fire SERVICE_RECOVERED incident.
    Marks end of incident for MTTR calculation.
    """
    previous = _previous_slo_states.get(service_id)
    was_bad = previous in [SLOState.VIOLATED, SLOState.AT_RISK]
    is_good = new_state == SLOState.OK
    return was_bad and is_good


# ── Reset state tracking ──────────────────────────────────────────────────────
def reset_slo_state_tracking():
    """
    Clears all previous SLO state records.
    Called by experiment_runner.py between runs.
    """
    _previous_slo_states.clear()
    print("[slo_calculator] SLO state tracking reset.", flush=True)


# ── Pretty print for debugging ────────────────────────────────────────────────
def print_slo_summary(slo_states: dict[str, ServiceSLOState]):
    """
    Prints a clean summary of all SLO states.
    Called by controller/main.py each loop for visibility.
    """
    state_icons = {
        SLOState.OK: "✅",
        SLOState.AT_RISK: "⚠️ ",
        SLOState.VIOLATED: "❌",
    }

    print("\n[slo_calculator] ── SLO Status ──────────────────────", flush=True)
    for sid, state in slo_states.items():
        icon = state_icons.get(state.slo_state, "❓")
        print(
            f"  {icon} {sid:<22} "
            f"state={state.slo_state.value:<10} "
            f"p95={state.p95_latency_ms:>7.1f}ms "
            f"(SLO≤{state.slo_max_latency_ms}ms)  "
            f"err={state.error_rate_pct:>5.1f}%  "
            f"avail={state.availability_pct:>6.1f}%",
            flush=True,
        )
    print("[slo_calculator] ─────────────────────────────────────\n", flush=True)
