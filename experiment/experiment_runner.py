import asyncio
import time
import os
import csv
import json
from pathlib import Path
from datetime import datetime

from load_generator import run_load, stop_load, get_stats
from fault_injector import (
    inject_fault,
    recover_fault,
    reset_all,
    list_scenarios,
    SCENARIOS,
)

# ── Config ────────────────────────────────────────────────────────────────────
RESULTS_DIR = Path(__file__).parent.parent / "results"
SUMMARY_CSV = RESULTS_DIR / "experiment_summary.csv"
TIMELINE_CSV = RESULTS_DIR / "experiment_timeline.csv"

SUMMARY_HEADERS = [
    "run_id",
    "mode",
    "scenario_id",
    "scenario_name",
    "run_start",
    "fault_injected_at",
    "fault_recovered_at",
    "run_end",
    "fault_duration_sec",
    "total_duration_sec",
    "total_requests",
    "successful_requests",
    "failed_requests",
    "success_rate_pct",
    "avg_latency_ms",
    "notes",
]

TIMELINE_HEADERS = [
    "timestamp",
    "run_id",
    "mode",
    "scenario_id",
    "event",
]

# ── Controller modes to test ──────────────────────────────────────────────────
MODES = ["slo_aware", "metric_only", "manual"]

# ── Timing config (seconds) ───────────────────────────────────────────────────
BASELINE_SEC = 30  # collect baseline before fault
FAULT_SEC = 40  # how long fault runs
RECOVERY_SEC = 40  # observe recovery after fault cleared
RESET_WAIT_SEC = 15  # wait between scenarios for clean state
LOAD_RPS = 2  # requests per second during experiment

# ── Global run counter ────────────────────────────────────────────────────────
_run_counter = 0


# ── Init CSVs ─────────────────────────────────────────────────────────────────
def _init_csvs():
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    if not SUMMARY_CSV.exists():
        with open(SUMMARY_CSV, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=SUMMARY_HEADERS).writeheader()

    if not TIMELINE_CSV.exists():
        with open(TIMELINE_CSV, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=TIMELINE_HEADERS).writeheader()


def _log_summary(row: dict):
    with open(SUMMARY_CSV, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=SUMMARY_HEADERS, extrasaction="ignore")
        writer.writerow(row)


def _log_timeline(run_id: str, mode: str, scenario_id: str, event: str):
    with open(TIMELINE_CSV, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=TIMELINE_HEADERS, extrasaction="ignore")
        writer.writerow(
            {
                "timestamp": _now(),
                "run_id": run_id,
                "mode": mode,
                "scenario_id": scenario_id,
                "event": event,
            }
        )


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


# ── Single scenario run ───────────────────────────────────────────────────────
async def run_scenario(
    mode: str,
    scenario_id: str,
    run_id: str,
):
    """
    Runs one complete scenario for one controller mode.

    Timeline:
    [0s]                → start load generator
    [BASELINE_SEC]      → inject fault
    [BASELINE + FAULT]  → recover fault (or let controller recover it)
    [+ RECOVERY_SEC]    → stop load, record results

    Total per scenario = BASELINE + FAULT + RECOVERY = ~110s
    """
    global _run_counter

    scenario = next((s for s in SCENARIOS if s.id == scenario_id), None)
    if not scenario:
        print(f"[runner] ⚠️ Unknown scenario {scenario_id}", flush=True)
        return

    run_start = time.time()

    print(f"\n{'═' * 60}", flush=True)
    print(f"  RUN  : {run_id}", flush=True)
    print(f"  MODE : {mode.upper()}", flush=True)
    print(f"  FAULT: {scenario.id} — {scenario.name}", flush=True)
    print(f"{'═' * 60}\n", flush=True)

    _log_timeline(run_id, mode, scenario_id, "RUN_START")

    # ── Phase 1: Baseline load ────────────────────────────────────────────────
    print(
        f"[runner] 📊 Phase 1: Baseline load for {BASELINE_SEC}s...",
        flush=True,
    )
    _log_timeline(run_id, mode, scenario_id, "BASELINE_START")

    load_task = asyncio.create_task(
        run_load(
            duration_sec=BASELINE_SEC + FAULT_SEC + RECOVERY_SEC,
            rps=LOAD_RPS,
            mode=mode,
            print_every=10,
        )
    )

    await asyncio.sleep(BASELINE_SEC)
    _log_timeline(run_id, mode, scenario_id, "BASELINE_END")

    # ── Phase 2: Inject fault ─────────────────────────────────────────────────
    fault_injected_at = time.time()
    print(
        f"\n[runner] 💥 Phase 2: Injecting fault {scenario_id}...",
        flush=True,
    )
    _log_timeline(run_id, mode, scenario_id, "FAULT_INJECTED")

    await inject_fault(scenario_id)

    # Wait for fault duration
    print(
        f"[runner] ⏳ Fault active for {FAULT_SEC}s " f"(controller is responding)...",
        flush=True,
    )
    await asyncio.sleep(FAULT_SEC)

    # ── Phase 3: Recover fault ────────────────────────────────────────────────
    fault_recovered_at = time.time()
    print(
        f"\n[runner] 🔧 Phase 3: Recovering fault {scenario_id}...",
        flush=True,
    )
    _log_timeline(run_id, mode, scenario_id, "FAULT_RECOVERED")

    await recover_fault(scenario_id)

    # Observe recovery
    print(
        f"[runner] 👀 Observing recovery for {RECOVERY_SEC}s...",
        flush=True,
    )
    await asyncio.sleep(RECOVERY_SEC)

    # ── Stop load ─────────────────────────────────────────────────────────────
    stop_load()
    await asyncio.sleep(1)  # let load_task finish cleanly

    if not load_task.done():
        load_task.cancel()
        try:
            await load_task
        except asyncio.CancelledError:
            pass

    run_end = time.time()
    stats = get_stats()
    total_dur = round(run_end - run_start, 1)
    fault_dur = round(fault_recovered_at - fault_injected_at, 1)

    total_reqs = stats.get("total", 0)
    success = stats.get("success", 0)
    failed = stats.get("failed", 0)
    avg_lat = (
        round(stats.get("total_latency_ms", 0) / total_reqs, 1) if total_reqs > 0 else 0
    )
    success_rt = round(success / total_reqs * 100, 1) if total_reqs > 0 else 0

    _log_timeline(run_id, mode, scenario_id, "RUN_END")

    # ── Write summary row ──────────────────────────────────────────────────────
    _log_summary(
        {
            "run_id": run_id,
            "mode": mode,
            "scenario_id": scenario_id,
            "scenario_name": scenario.name,
            "run_start": datetime.fromtimestamp(run_start).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "fault_injected_at": datetime.fromtimestamp(fault_injected_at).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "fault_recovered_at": datetime.fromtimestamp(fault_recovered_at).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "run_end": datetime.fromtimestamp(run_end).strftime("%Y-%m-%d %H:%M:%S"),
            "fault_duration_sec": fault_dur,
            "total_duration_sec": total_dur,
            "total_requests": total_reqs,
            "successful_requests": success,
            "failed_requests": failed,
            "success_rate_pct": success_rt,
            "avg_latency_ms": avg_lat,
            "notes": "",
        }
    )

    # ── Print run summary ──────────────────────────────────────────────────────
    print(f"\n{'─' * 55}", flush=True)
    print(f"[runner] ✅ RUN COMPLETE: {run_id}", flush=True)
    print(f"  Scenario      : {scenario.id} — {scenario.name}", flush=True)
    print(f"  Mode          : {mode}", flush=True)
    print(f"  Total Duration: {total_dur}s", flush=True)
    print(f"  Fault Duration: {fault_dur}s", flush=True)
    print(f"  Total Requests: {total_reqs}", flush=True)
    print(f"  Success Rate  : {success_rt}%", flush=True)
    print(f"  Avg Latency   : {avg_lat}ms", flush=True)
    print(f"{'─' * 55}\n", flush=True)


# ── Full experiment suite ─────────────────────────────────────────────────────
async def run_full_experiment(
    modes: list[str] = None,
    scenarios: list[str] = None,
):
    """
    Runs all mode × scenario combinations.
    Default: 3 modes × 6 scenarios = 18 runs.
    Each run ≈ 110s → total ≈ 18 × 110s + resets ≈ 35 minutes.

    Args:
        modes     : list of modes to test (default: all 3)
        scenarios : list of scenario IDs to test (default: all 6)
    """
    global _run_counter

    if modes is None:
        modes = MODES
    if scenarios is None:
        scenarios = [s.id for s in SCENARIOS]

    _init_csvs()

    total_runs = len(modes) * len(scenarios)
    current = 0

    print(f"\n{'═' * 60}", flush=True)
    print(f"  SLO-AWARE SELF-HEALING EXPERIMENT", flush=True)
    print(f"  Modes     : {modes}", flush=True)
    print(f"  Scenarios : {scenarios}", flush=True)
    print(f"  Total Runs: {total_runs}", flush=True)
    print(
        f"  Est. Time : ~{total_runs * (BASELINE_SEC + FAULT_SEC + RECOVERY_SEC + RESET_WAIT_SEC) // 60} minutes",
        flush=True,
    )
    print(f"{'═' * 60}\n", flush=True)

    exp_start = time.time()

    for mode in modes:
        for scenario_id in scenarios:
            current += 1
            _run_counter += 1
            run_id = f"RUN-{_run_counter:03d}-{mode[:3].upper()}-{scenario_id}"

            print(
                f"[runner] ▶️  Starting run {current}/{total_runs}: " f"{run_id}",
                flush=True,
            )

            # Reset everything before each run
            print(
                f"[runner] 🔄 Resetting services before run...",
                flush=True,
            )
            await reset_all()
            await asyncio.sleep(RESET_WAIT_SEC)

            # Run the scenario
            try:
                await run_scenario(mode, scenario_id, run_id)
            except Exception as e:
                print(
                    f"[runner] ❌ Run {run_id} failed: {e}",
                    flush=True,
                )
                _log_timeline(run_id, mode, scenario_id, f"ERROR: {str(e)}")

            # Gap between runs
            if current < total_runs:
                print(
                    f"[runner] ⏸  Waiting {RESET_WAIT_SEC}s before next run...",
                    flush=True,
                )
                await asyncio.sleep(RESET_WAIT_SEC)

    exp_duration = round(time.time() - exp_start, 0)
    print(f"\n{'═' * 60}", flush=True)
    print(f"  EXPERIMENT COMPLETE", flush=True)
    print(f"  Total Runs      : {total_runs}", flush=True)
    print(f"  Total Duration  : {exp_duration}s", flush=True)
    print(f"  Results saved to: {RESULTS_DIR}", flush=True)
    print(f"{'═' * 60}\n", flush=True)

    _print_results_preview()


# ── Quick single scenario test ────────────────────────────────────────────────
async def run_single(mode: str, scenario_id: str):
    """
    Runs a single mode + scenario.
    Use this to test one scenario before running the full suite.
    """
    global _run_counter
    _init_csvs()
    _run_counter += 1
    run_id = f"RUN-{_run_counter:03d}-{mode[:3].upper()}-{scenario_id}"

    await reset_all()
    await asyncio.sleep(10)
    await run_scenario(mode, scenario_id, run_id)


# ── Results preview ───────────────────────────────────────────────────────────
def _print_results_preview():
    """Prints a quick summary table from experiment_summary.csv."""
    if not SUMMARY_CSV.exists():
        return

    rows = []
    with open(SUMMARY_CSV, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        return

    print("\n[runner] 📊 RESULTS PREVIEW", flush=True)
    print(
        f"  {'RUN_ID':<30} {'MODE':<12} {'SCENARIO':<6} "
        f"{'SUCCESS%':>8} {'AVG_LAT':>8}",
        flush=True,
    )
    print("  " + "─" * 70, flush=True)

    for row in rows[-18:]:  # last 18 runs
        print(
            f"  {row['run_id']:<30} "
            f"{row['mode']:<12} "
            f"{row['scenario_id']:<6} "
            f"{row['success_rate_pct']:>7}% "
            f"{row['avg_latency_ms']:>7}ms",
            flush=True,
        )
    print()


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="SLO-Aware Self-Healing Experiment Runner"
    )
    parser.add_argument(
        "--mode",
        type=str,
        default="all",
        help="Controller mode: slo_aware / metric_only / manual / all",
    )
    parser.add_argument(
        "--scenario",
        type=str,
        default="all",
        help="Scenario ID: S1-S6 / all",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all scenarios and exit",
    )
    args = parser.parse_args()

    if args.list:
        list_scenarios()
    else:
        modes = MODES if args.mode == "all" else [args.mode]
        scenarios = (
            [s.id for s in SCENARIOS] if args.scenario == "all" else [args.scenario]
        )

        asyncio.run(
            run_full_experiment(
                modes=modes,
                scenarios=scenarios,
            )
        )
