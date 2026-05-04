import os
import asyncio
import time
from dotenv import load_dotenv

from models import ControllerMode, SLOState, IncidentType
from metrics import poll_all_services, clear_metrics_store, print_metrics_summary
from slo_calculator import (
    compute_all_slo_states,
    slo_state_changed,
    is_recovered,
    reset_slo_state_tracking,
    print_slo_summary,
)
from incident_detector import (
    detect_incidents,
    reset_incident_tracking,
)
from policy_engine import generate_action_plans
from actuator import execute_action_plan, reset_all_service_states
from knowledge_store import (
    init_csv_files,
    log_metric,
    log_slo_state_change,
    log_incident,
    log_action_plan,
    log_action_result,
    log_slo_restored,
    reset_knowledge_store,
)

load_dotenv()

# ── Controller config ─────────────────────────────────────────────────────────
POLL_INTERVAL_SEC = int(os.getenv("CONTROLLER_POLL_INTERVAL_SEC", "5"))
WARMUP_CYCLES = 10  # skip incident detection for first 30s (6 × 5s)


def _load_mode() -> ControllerMode:
    mode_str = os.getenv("CONTROLLER_MODE", "slo_aware").lower()
    try:
        return ControllerMode(mode_str)
    except ValueError:
        print(
            f"[main] ⚠️ Unknown mode '{mode_str}', defaulting to slo_aware.",
            flush=True,
        )
        return ControllerMode.SLO_AWARE


# ── Bootstrap ─────────────────────────────────────────────────────────────────
async def bootstrap(mode: ControllerMode):
    """
    Runs once at startup.
    Waits for all services to be healthy before starting MAPE-K loop.
    """
    print("=" * 60, flush=True)
    print(f"  SLO-Aware Self-Healing Framework", flush=True)
    print(f"  Controller Mode : {mode.value.upper()}", flush=True)
    print(f"  Poll Interval   : {POLL_INTERVAL_SEC}s", flush=True)
    print(f"  Warmup Cycles   : {WARMUP_CYCLES}", flush=True)
    print("=" * 60, flush=True)

    # Init CSV files
    init_csv_files(mode)

    # Wait for services to be available
    print("[main] ⏳ Waiting for services to become healthy...", flush=True)
    await _wait_for_all_services_healthy()
    print("[main] ✅ All services healthy. Starting MAPE-K loop.\n", flush=True)


async def _wait_for_all_services_healthy(max_wait_sec: int = 120):
    """
    Polls all services until all are healthy or timeout.
    Prevents controller from starting before services are ready.
    """
    deadline = time.time() + max_wait_sec
    service_ids = ["frontend-service", "backend-service", "db-service"]

    while time.time() < deadline:
        snapshots = await poll_all_services()
        all_healthy = all(
            snapshots.get(sid) and snapshots[sid].success for sid in service_ids
        )
        if all_healthy:
            return
        await asyncio.sleep(3)

    print(
        "[main] ⚠️ Services not all healthy after timeout. " "Starting anyway...",
        flush=True,
    )


# ── MAPE-K Loop ───────────────────────────────────────────────────────────────
async def mape_k_loop(mode: ControllerMode):
    """
    The core MAPE-K loop. Runs forever until stopped.

    Each cycle:
    M → Monitor   : poll_all_services()
    A → Analyze   : compute_all_slo_states() + detect_incidents()
    P → Plan      : generate_action_plans()
    E → Execute   : execute_action_plan()
    K → Knowledge : log everything to CSV

    Cycle time = POLL_INTERVAL_SEC (default 5s)
    First WARMUP_CYCLES cycles collect baseline only — no incident detection.
    """
    cycle = 0

    while True:
        cycle += 1
        cycle_start = time.time()

        print(
            f"\n[main] ── Cycle {cycle} " f"{'─' * 40}",
            flush=True,
        )

        # ── M: MONITOR ────────────────────────────────────────────────────────
        snapshots = await poll_all_services()

        # Log all raw metrics
        for snapshot in snapshots.values():
            log_metric(snapshot)

        # Print metrics summary every 5 cycles
        if cycle % 5 == 0:
            print_metrics_summary()

        # ── WARMUP PHASE — collect baseline, skip all analysis ────────────────
        if cycle <= WARMUP_CYCLES:
            print(
                f"[main] ⏳ Warmup {cycle}/{WARMUP_CYCLES} "
                f"— collecting baseline metrics, no incident detection.",
                flush=True,
            )
            elapsed = time.time() - cycle_start
            await asyncio.sleep(max(0, POLL_INTERVAL_SEC - elapsed))
            continue

        # ── A: ANALYZE — SLO States ───────────────────────────────────────────
        slo_states = compute_all_slo_states()

        # Log SLO state changes
        for service_id, slo_state in slo_states.items():
            if slo_state_changed(service_id, slo_state.slo_state):
                log_slo_state_change(slo_state)

                # Log restoration event
                if slo_state.slo_state == SLOState.OK:
                    log_slo_restored(service_id, slo_state)
                    print(
                        f"[main] 🟢 {service_id} SLO restored → OK",
                        flush=True,
                    )

        # Print SLO summary every 3 cycles
        if cycle % 3 == 0 and slo_states:
            print_slo_summary(slo_states)

        # ── A: ANALYZE — Incident Detection ───────────────────────────────────
        incidents = detect_incidents(slo_states)

        if incidents:
            print(
                f"[main] 🚨 {len(incidents)} incident(s) detected:",
                flush=True,
            )
            for incident in incidents:
                print(
                    f"        → {incident.incident_id} "
                    f"{incident.incident_type.value} "
                    f"on {incident.service_id} "
                    f"[SLO={incident.slo_state.value}]",
                    flush=True,
                )
                log_incident(incident)

        # ── P: PLAN ───────────────────────────────────────────────────────────
        plans = generate_action_plans(incidents, mode)

        if plans:
            print(
                f"[main] 📋 {len(plans)} action plan(s) generated.",
                flush=True,
            )
            for plan in plans:
                log_action_plan(plan)

        # ── E: EXECUTE ────────────────────────────────────────────────────────
        for plan in plans:
            print(
                f"[main] ⚡ Executing plan {plan.incident_id} "
                f"(policy={plan.policy_id})",
                flush=True,
            )
            results = await execute_action_plan(plan)

            for result in results:
                log_action_result(result)

                status = "✅" if result.success else "❌"
                print(
                    f"[main] {status} {result.action.value} "
                    f"on {result.target}: {result.result_msg}",
                    flush=True,
                )

        # ── Cycle timing ──────────────────────────────────────────────────────
        elapsed = time.time() - cycle_start
        sleep_time = max(0, POLL_INTERVAL_SEC - elapsed)

        print(
            f"[main] ⏱  Cycle {cycle} done in {elapsed:.2f}s. "
            f"Next in {sleep_time:.1f}s.",
            flush=True,
        )

        await asyncio.sleep(sleep_time)


# ── Entry point ───────────────────────────────────────────────────────────────
async def main():
    mode = _load_mode()
    await bootstrap(mode)
    await mape_k_loop(mode)


if __name__ == "__main__":
    asyncio.run(main())
