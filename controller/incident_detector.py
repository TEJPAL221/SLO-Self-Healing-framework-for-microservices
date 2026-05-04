import time
from models import (
    ServiceSLOState,
    SLOState,
    Incident,
    IncidentType,
    ServicePriority,
)
from metrics import get_last_n_snapshots
from slo_calculator import is_recovered

# ── Incident ID counter ───────────────────────────────────────────────────────
_incident_counter = 0
_active_incidents: dict[str, Incident] = {}  # service_id → active incident
_resolved_incidents: list[Incident] = []  # all resolved incidents


def _next_incident_id() -> str:
    global _incident_counter
    _incident_counter += 1
    return f"INC-{_incident_counter:04d}"


# ── Main detection entry point ────────────────────────────────────────────────
def detect_incidents(slo_states: dict[str, ServiceSLOState]) -> list[Incident]:
    """
    Analyzes SLO states and metric patterns to detect incidents.
    Called by controller/main.py every poll cycle (Analyze phase).

    Detection order matters:
    1. SERVICE_CRASH          (consecutive failures → highest urgency)
    2. SERVICE_RECOVERED      (was bad, now OK → trigger cleanup actions)
    3. RESOURCE_SATURATION    (concurrency limit hit)
    4. LATENCY_SPIKE          (p95 latency spike)
    5. ERROR_BURST            (error rate spike)
    6. NETWORK_DEGRADATION    (DB slow mode cascading latency)
    7. LOW_UTILIZATION        (all OK + capacity over-provisioned)

    Returns list of NEW incidents detected this cycle.
    """
    new_incidents = []

    for service_id, slo_state in slo_states.items():

        # ── 1. SERVICE_CRASH detection ────────────────────────────────────────
        crash = _detect_service_crash(service_id, slo_state)
        if crash:
            new_incidents.append(crash)
            continue  # crash supersedes all other incidents

        # ── 2. SERVICE_RECOVERED detection ───────────────────────────────────
        recovered = _detect_recovery(service_id, slo_state)
        if recovered:
            new_incidents.append(recovered)
            continue  # recovery supersedes fault incidents

        # ── 3. RESOURCE_SATURATION detection ─────────────────────────────────
        saturation = _detect_resource_saturation(service_id, slo_state)
        if saturation:
            new_incidents.append(saturation)

        # ── 4. LATENCY_SPIKE detection ────────────────────────────────────────
        latency = _detect_latency_spike(service_id, slo_state)
        if latency:
            new_incidents.append(latency)

        # ── 5. ERROR_BURST detection ──────────────────────────────────────────
        error_burst = _detect_error_burst(service_id, slo_state)
        if error_burst:
            new_incidents.append(error_burst)

        # ── 6. NETWORK_DEGRADATION detection ─────────────────────────────────
        net_deg = _detect_network_degradation(service_id, slo_state)
        if net_deg:
            new_incidents.append(net_deg)

    # ── 7. LOW_UTILIZATION detection (system-wide check) ─────────────────────
    low_util = _detect_low_utilization(slo_states)
    if low_util:
        new_incidents.extend(low_util)

    # Track new incidents
    for incident in new_incidents:
        if incident.incident_type != IncidentType.SERVICE_RECOVERED:
            _active_incidents[incident.service_id] = incident

    return new_incidents


# ── DETECTOR 1: Service Crash ─────────────────────────────────────────────────
def _detect_service_crash(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects service crash from 3 consecutive failed health polls.
    Most reliable crash signal — not just one bad poll.
    """
    last_3 = get_last_n_snapshots(service_id, 3)

    if len(last_3) < 3:
        return None

    all_failed = all(not s.success for s in last_3)
    if not all_failed:
        return None

    # Avoid re-raising same crash if already active
    existing = _active_incidents.get(service_id)
    if existing and existing.incident_type == IncidentType.SERVICE_CRASH:
        existing.repeat_count += 1
        return None

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.SERVICE_CRASH,
        slo_state=slo_state.slo_state,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"{service_id} has failed 3 consecutive health checks. "
            f"Availability={slo_state.availability_pct:.1f}%, "
            f"SLO={slo_state.slo_state.value}"
        ),
        affected_services=_get_downstream_services(service_id),
    )


# ── DETECTOR 2: Service Recovered ────────────────────────────────────────────
def _detect_recovery(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects when a service returns to OK after VIOLATED/AT_RISK.
    Fires SERVICE_RECOVERED → triggers cleanup actions (RESTORE_DEGRADE etc).
    This is the end-of-incident marker for MTTR calculation.
    """
    if not is_recovered(service_id, slo_state.slo_state):
        return None

    # Clear from active incidents
    resolved = _active_incidents.pop(service_id, None)
    if resolved:
        _resolved_incidents.append(resolved)

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.SERVICE_RECOVERED,
        slo_state=SLOState.OK,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"{service_id} has recovered. "
            f"p95={slo_state.p95_latency_ms:.1f}ms, "
            f"avail={slo_state.availability_pct:.1f}%, "
            f"SLO=OK"
        ),
    )


# ── DETECTOR 3: Resource Saturation ──────────────────────────────────────────
def _detect_resource_saturation(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects resource saturation from latest health snapshot.
    backend-service reports active_requests and max_concurrency.
    Fires when active_requests >= 90% of max_concurrency.

    KEY PAPER POINT:
    - SLO_AWARE mode: only acts if slo_state is VIOLATED or AT_RISK (P003)
    - METRIC_ONLY mode: acts regardless of SLO state (P004)
    - slo_state OK + saturation → LOG_ONLY in SLO_AWARE (P005)
    """
    if service_id != "backend-service":
        return None

    last = get_last_n_snapshots(service_id, 1)
    if not last:
        return None

    snapshot = last[0]
    if snapshot.active_requests is None or snapshot.max_concurrency is None:
        return None

    utilization = snapshot.active_requests / max(snapshot.max_concurrency, 1)
    if utilization < 0.9:
        return None

    # Avoid duplicate
    existing = _active_incidents.get(service_id)
    if existing and existing.incident_type == IncidentType.RESOURCE_SATURATION:
        return None

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.RESOURCE_SATURATION,
        slo_state=slo_state.slo_state,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"{service_id} saturated: "
            f"{snapshot.active_requests}/{snapshot.max_concurrency} "
            f"concurrent requests ({utilization*100:.0f}% capacity). "
            f"SLO={slo_state.slo_state.value}"
        ),
        affected_services=["frontend-service"],
    )


# ── DETECTOR 4: Latency Spike ─────────────────────────────────────────────────
def _detect_latency_spike(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects latency spike when p95 exceeds SLO target.
    Only fires if slo_state is VIOLATED or AT_RISK with latency violation.
    """
    if slo_state.slo_state == SLOState.OK:
        return None

    if "latency_violation" not in slo_state.violations and "latency_at_risk" not in (
        slo_state.violations or []
    ):
        # Check AT_RISK latency flag too
        if slo_state.p95_latency_ms <= slo_state.slo_max_latency_ms:
            return None

    # Avoid duplicate with crash
    existing = _active_incidents.get(service_id)
    if existing and existing.incident_type in [
        IncidentType.SERVICE_CRASH,
        IncidentType.LATENCY_SPIKE,
    ]:
        return None

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.LATENCY_SPIKE,
        slo_state=slo_state.slo_state,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"{service_id} latency spike: "
            f"p95={slo_state.p95_latency_ms:.1f}ms "
            f"(SLO≤{slo_state.slo_max_latency_ms}ms). "
            f"SLO={slo_state.slo_state.value}"
        ),
        affected_services=_get_downstream_services(service_id),
    )


# ── DETECTOR 5: Error Burst ───────────────────────────────────────────────────
def _detect_error_burst(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects error rate burst when error rate exceeds SLO target.
    Fires when error_rate_violation present in violations.
    """
    if "error_rate_violation" not in slo_state.violations:
        return None

    existing = _active_incidents.get(service_id)
    if existing and existing.incident_type in [
        IncidentType.SERVICE_CRASH,
        IncidentType.ERROR_BURST,
    ]:
        return None

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.ERROR_BURST,
        slo_state=slo_state.slo_state,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"{service_id} error burst: "
            f"error_rate={slo_state.error_rate_pct:.1f}% "
            f"(SLO≤{slo_state.slo_max_error_rate}%). "
            f"SLO={slo_state.slo_state.value}"
        ),
        affected_services=_get_downstream_services(service_id),
    )


# ── DETECTOR 6: Network Degradation ──────────────────────────────────────────
def _detect_network_degradation(
    service_id: str,
    slo_state: ServiceSLOState,
) -> Incident | None:
    """
    Detects DB slow mode cascading as network degradation.
    Fires when db-service slow_mode=True is reported in health check.
    """
    if service_id != "db-service":
        return None

    last = get_last_n_snapshots(service_id, 1)
    if not last:
        return None

    snapshot = last[0]
    if not snapshot.slow_mode:
        return None

    existing = _active_incidents.get(service_id)
    if existing and existing.incident_type == IncidentType.NETWORK_DEGRADATION:
        return None

    return Incident(
        incident_id=_next_incident_id(),
        service_id=service_id,
        incident_type=IncidentType.NETWORK_DEGRADATION,
        slo_state=slo_state.slo_state,
        priority=slo_state.priority,
        tier=slo_state.tier,
        detection_time=time.time(),
        description=(
            f"db-service slow mode active: "
            f"p95={slo_state.p95_latency_ms:.1f}ms "
            f"(SLO≤{slo_state.slo_max_latency_ms}ms). "
            f"Cascading latency to backend and frontend."
        ),
        affected_services=["backend-service", "frontend-service"],
    )


# ── DETECTOR 7: Low Utilization ───────────────────────────────────────────────
def _detect_low_utilization(
    slo_states: dict[str, ServiceSLOState],
) -> list[Incident]:
    """
    Detects over-provisioning when all SLOs are OK.
    Fires LOW_UTILIZATION for backend if concurrency limit was
    previously raised and is no longer needed.
    Used by P010 to trigger DECREASE_CAPACITY (scale down).
    """
    incidents = []

    all_ok = all(s.slo_state == SLOState.OK for s in slo_states.values())
    if not all_ok:
        return incidents

    last = get_last_n_snapshots("backend-service", 1)
    if not last:
        return incidents

    snapshot = last[0]
    if snapshot.max_concurrency is None:
        return incidents

    # If concurrency was previously raised above default (50) and all SLOs OK
    if snapshot.max_concurrency > 50:
        existing = _active_incidents.get("backend-service")
        if existing and existing.incident_type == IncidentType.LOW_UTILIZATION:
            return incidents

        backend_state = slo_states.get("backend-service")
        if backend_state:
            incidents.append(
                Incident(
                    incident_id=_next_incident_id(),
                    service_id="backend-service",
                    incident_type=IncidentType.LOW_UTILIZATION,
                    slo_state=SLOState.OK,
                    priority=backend_state.priority,
                    tier=backend_state.tier,
                    detection_time=time.time(),
                    description=(
                        f"backend-service over-provisioned: "
                        f"max_concurrency={snapshot.max_concurrency} "
                        f"but all SLOs are OK. "
                        f"Safe to scale down."
                    ),
                )
            )

    return incidents


# ── Helper: Downstream services ──────────────────────────────────────────────
def _get_downstream_services(service_id: str) -> list[str]:
    """
    Returns services that depend on the given service.
    Used to populate affected_services in Incident for cascade tracking.
    """
    downstream = {
        "db-service": ["backend-service", "frontend-service"],
        "backend-service": ["frontend-service"],
        "frontend-service": [],
    }
    return downstream.get(service_id, [])


# ── Accessors ─────────────────────────────────────────────────────────────────
def get_active_incidents() -> dict[str, Incident]:
    return _active_incidents.copy()


def get_resolved_incidents() -> list[Incident]:
    return _resolved_incidents.copy()


def reset_incident_tracking():
    """
    Clears all incident state.
    Called by experiment_runner.py between runs.
    """
    global _incident_counter
    _incident_counter = 0
    _active_incidents.clear()
    _resolved_incidents.clear()
    print("[incident_detector] Incident tracking reset.", flush=True)
