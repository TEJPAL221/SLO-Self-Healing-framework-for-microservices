import asyncio
import httpx
import subprocess
import time
import os
from dataclasses import dataclass

# ── Service URLs ──────────────────────────────────────────────────────────────
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8001")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8002")
DB_URL = os.getenv("DB_URL", "http://localhost:8003")

# ── Container names (must match docker-compose.yml container_name) ────────────
CONTAINERS = {
    "frontend-service": "frontend-service",
    "backend-service": "backend-service",
    "db-service": "db-service",
}


# ── Fault scenario descriptor ─────────────────────────────────────────────────
@dataclass
class FaultScenario:
    id: str
    name: str
    description: str
    inject_fn: str  # name of function to call for injection
    recover_fn: str  # name of function to call for recovery
    duration_sec: int  # how long fault runs before auto-recovery


# ── All 6 Fault Scenarios ─────────────────────────────────────────────────────
SCENARIOS = [
    FaultScenario(
        id="S1",
        name="Backend Service Crash",
        description="Stop backend-service container. "
        "Frontend calls fail. Controller detects SERVICE_CRASH, "
        "executes RESTART.",
        inject_fn="inject_backend_crash",
        recover_fn="recover_backend_crash",
        duration_sec=30,
    ),
    FaultScenario(
        id="S2",
        name="DB Service Crash",
        description="Stop db-service container. "
        "Backend DB calls fail. Controller detects SERVICE_CRASH, "
        "executes RESTART + REPLICA_DB.",
        inject_fn="inject_db_crash",
        recover_fn="recover_db_crash",
        duration_sec=30,
    ),
    FaultScenario(
        id="S3",
        name="Resource Saturation",
        description="Set backend concurrency limit to 1. "
        "Requests queue up. Controller detects RESOURCE_SATURATION, "
        "executes INCREASE_CAPACITY.",
        inject_fn="inject_resource_saturation",
        recover_fn="recover_resource_saturation",
        duration_sec=40,
    ),
    FaultScenario(
        id="S4",
        name="Frontend Latency Spike",
        description="Enable slow mode on frontend-service. "
        "p95 latency exceeds SLO. Controller detects LATENCY_SPIKE, "
        "executes DEGRADE.",
        inject_fn="inject_frontend_latency",
        recover_fn="recover_frontend_latency",
        duration_sec=30,
    ),
    FaultScenario(
        id="S5",
        name="Cascading Failure",
        description="Stop db-service, then stop backend-service after 10s. "
        "Full cascade. Controller detects multiple incidents, "
        "executes RESTART chain.",
        inject_fn="inject_cascade_failure",
        recover_fn="recover_cascade_failure",
        duration_sec=45,
    ),
    FaultScenario(
        id="S6",
        name="DB Network Degradation",
        description="Enable slow mode on db-service. "
        "DB responses slow → backend latency spikes → frontend SLO hit. "
        "Controller detects NETWORK_DEGRADATION, executes REPLICA_DB.",
        inject_fn="inject_db_slow_mode",
        recover_fn="recover_db_slow_mode",
        duration_sec=35,
    ),
]


# ── ─────────────────────────────────────────────────────────────────────────
# INJECTION FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────────


# ── S1: Backend Crash ─────────────────────────────────────────────────────────
async def inject_backend_crash():
    """Stops backend-service container."""
    print("[fault_injector] 💥 S1: Stopping backend-service...", flush=True)
    _docker_stop("backend-service")


async def recover_backend_crash():
    """Restarts backend-service container."""
    print("[fault_injector] 🔧 S1: Restarting backend-service...", flush=True)
    _docker_start("backend-service")
    await _wait_healthy(BACKEND_URL, max_wait=30)


# ── S2: DB Crash ──────────────────────────────────────────────────────────────
async def inject_db_crash():
    """Stops db-service container."""
    print("[fault_injector] 💥 S2: Stopping db-service...", flush=True)
    _docker_stop("db-service")


async def recover_db_crash():
    """Restarts db-service container."""
    print("[fault_injector] 🔧 S2: Restarting db-service...", flush=True)
    _docker_start("db-service")
    await _wait_healthy(DB_URL, max_wait=30)


# ── S3: Resource Saturation ───────────────────────────────────────────────────
async def inject_resource_saturation():
    """Sets backend concurrency limit to 1 via admin endpoint."""
    print(
        "[fault_injector] 💥 S3: Setting backend concurrency limit to 1...",
        flush=True,
    )
    await _http_post(
        f"{BACKEND_URL}/admin/concurrency",
        params={"limit": 1},
    )


async def recover_resource_saturation():
    """Restores backend concurrency limit to default (50)."""
    print(
        "[fault_injector] 🔧 S3: Restoring backend concurrency to 50...",
        flush=True,
    )
    await _http_post(
        f"{BACKEND_URL}/admin/concurrency",
        params={"limit": 50},
    )


# ── S4: Frontend Latency Spike ────────────────────────────────────────────────
async def inject_frontend_latency():
    """Enables slow mode on frontend-service (adds 800ms delay)."""
    print(
        "[fault_injector] 💥 S4: Enabling frontend slow mode...",
        flush=True,
    )
    await _http_post(
        f"{FRONTEND_URL}/admin/slow-mode",
        params={"enable": "true", "delay_ms": 800},
    )


async def recover_frontend_latency():
    """Disables slow mode on frontend-service."""
    print(
        "[fault_injector] 🔧 S4: Disabling frontend slow mode...",
        flush=True,
    )
    await _http_post(
        f"{FRONTEND_URL}/admin/slow-mode",
        params={"enable": "false"},
    )


# ── S5: Cascading Failure ─────────────────────────────────────────────────────
async def inject_cascade_failure():
    """
    Stops db-service first, then stops backend-service after 10s.
    Simulates full cascade: DB down → backend errors → frontend SLO hit.
    """
    print(
        "[fault_injector] 💥 S5: Cascade — stopping db-service...",
        flush=True,
    )
    _docker_stop("db-service")

    print(
        "[fault_injector] 💥 S5: Cascade — waiting 10s then stopping backend...",
        flush=True,
    )
    await asyncio.sleep(10)
    _docker_stop("backend-service")


async def recover_cascade_failure():
    """Restarts both db-service and backend-service."""
    print(
        "[fault_injector] 🔧 S5: Recovering cascade — starting db-service...",
        flush=True,
    )
    _docker_start("db-service")
    await _wait_healthy(DB_URL, max_wait=30)

    print(
        "[fault_injector] 🔧 S5: Recovering cascade — starting backend-service...",
        flush=True,
    )
    _docker_start("backend-service")
    await _wait_healthy(BACKEND_URL, max_wait=30)


# ── S6: DB Network Degradation ────────────────────────────────────────────────
async def inject_db_slow_mode():
    """Enables slow mode on db-service (adds 400ms delay per query)."""
    print(
        "[fault_injector] 💥 S6: Enabling db-service slow mode...",
        flush=True,
    )
    await _http_post(
        f"{DB_URL}/admin/slow-mode",
        params={"enable": "true", "delay_ms": 400},
    )


async def recover_db_slow_mode():
    """Disables slow mode on db-service."""
    print(
        "[fault_injector] 🔧 S6: Disabling db-service slow mode...",
        flush=True,
    )
    await _http_post(
        f"{DB_URL}/admin/slow-mode",
        params={"enable": "false"},
    )


# ── ─────────────────────────────────────────────────────────────────────────
# MAIN INJECT / RECOVER ENTRY POINTS
# ─────────────────────────────────────────────────────────────────────────────


async def inject_fault(scenario_id: str):
    """
    Injects fault for the given scenario ID.
    Called by experiment_runner.py.
    """
    scenario = _get_scenario(scenario_id)
    if not scenario:
        print(f"[fault_injector] ⚠️ Unknown scenario: {scenario_id}", flush=True)
        return

    print(
        f"\n[fault_injector] ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        flush=True,
    )
    print(
        f"[fault_injector] 💥 INJECTING FAULT: {scenario.id} — {scenario.name}",
        flush=True,
    )
    print(
        f"[fault_injector]    {scenario.description}",
        flush=True,
    )
    print(
        f"[fault_injector] ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n",
        flush=True,
    )

    fn = _get_fn(scenario.inject_fn)
    if fn:
        await fn()


async def recover_fault(scenario_id: str):
    """
    Recovers fault for the given scenario ID.
    Called by experiment_runner.py after fault duration expires.
    """
    scenario = _get_scenario(scenario_id)
    if not scenario:
        return

    print(
        f"\n[fault_injector] 🔧 RECOVERING: {scenario.id} — {scenario.name}\n",
        flush=True,
    )

    fn = _get_fn(scenario.recover_fn)
    if fn:
        await fn()


async def reset_all():
    """
    Resets ALL services to clean state.
    Called by experiment_runner.py before each run.
    Ensures no leftover fault state between scenarios.
    """
    print("[fault_injector] 🔄 Resetting all services to clean state...", flush=True)

    # Ensure all containers are running
    for name in CONTAINERS:
        _docker_start(name)

    await asyncio.sleep(3)

    # Reset all admin endpoints
    resets = [
        (FRONTEND_URL, "/admin/slow-mode", {"enable": "false"}),
        (FRONTEND_URL, "/admin/degrade", {"enable": "false"}),
        (BACKEND_URL, "/admin/concurrency", {"limit": 50}),
        (BACKEND_URL, "/admin/reset", {}),
        (DB_URL, "/admin/slow-mode", {"enable": "false"}),
        (DB_URL, "/admin/reset", {}),
    ]

    for base_url, endpoint, params in resets:
        try:
            await _http_post(f"{base_url}{endpoint}", params=params)
        except Exception:
            pass

    print("[fault_injector] ✅ All services reset.", flush=True)


# ── ─────────────────────────────────────────────────────────────────────────
# DOCKER HELPERS
# ─────────────────────────────────────────────────────────────────────────────


def _docker_stop(container_name: str):
    """Stops a Docker container by name."""
    try:
        result = subprocess.run(
            ["docker", "stop", container_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            print(
                f"[fault_injector] 🛑 Container {container_name} stopped.",
                flush=True,
            )
        else:
            print(
                f"[fault_injector] ⚠️ Stop failed: {result.stderr.strip()}",
                flush=True,
            )
    except Exception as e:
        print(f"[fault_injector] ⚠️ docker stop error: {e}", flush=True)


def _docker_start(container_name: str):
    """Starts a stopped Docker container by name."""
    try:
        result = subprocess.run(
            ["docker", "start", container_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            print(
                f"[fault_injector] ▶️  Container {container_name} started.",
                flush=True,
            )
        else:
            print(
                f"[fault_injector] ⚠️ Start failed: {result.stderr.strip()}",
                flush=True,
            )
    except Exception as e:
        print(f"[fault_injector] ⚠️ docker start error: {e}", flush=True)


# ── HTTP helper ───────────────────────────────────────────────────────────────
async def _http_post(url: str, params: dict = {}):
    """Posts to a service admin endpoint."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url, params=params)
            resp.raise_for_status()
            print(
                f"[fault_injector] ✅ POST {url} params={params} → {resp.status_code}",
                flush=True,
            )
    except Exception as e:
        print(
            f"[fault_injector] ⚠️ POST {url} failed: {e}",
            flush=True,
        )


# ── Health waiter ─────────────────────────────────────────────────────────────
async def _wait_healthy(url: str, max_wait: int = 30):
    """Polls /health until 200 or timeout."""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{url}/health")
                if resp.status_code == 200:
                    print(
                        f"[fault_injector] ✅ {url} is healthy.",
                        flush=True,
                    )
                    return True
        except Exception:
            pass
        await asyncio.sleep(2)

    print(
        f"[fault_injector] ⏰ {url} did not recover in {max_wait}s.",
        flush=True,
    )
    return False


# ── Lookup helpers ────────────────────────────────────────────────────────────
def _get_scenario(scenario_id: str) -> FaultScenario | None:
    return next((s for s in SCENARIOS if s.id == scenario_id), None)


def _get_fn(fn_name: str):
    return globals().get(fn_name)


def list_scenarios():
    """Prints all available fault scenarios."""
    print("\n[fault_injector] Available Fault Scenarios:", flush=True)
    for s in SCENARIOS:
        print(
            f"  {s.id} — {s.name:<30} ({s.duration_sec}s) "
            f"| {s.description[:60]}...",
            flush=True,
        )
    print()


# ── Standalone test ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Fault Injector")
    parser.add_argument(
        "--scenario",
        type=str,
        default="list",
        help="Scenario ID: S1-S6, or 'list' to show all",
    )
    parser.add_argument(
        "--action",
        type=str,
        default="inject",
        choices=["inject", "recover", "reset"],
        help="Action: inject / recover / reset",
    )
    args = parser.parse_args()

    if args.scenario == "list":
        list_scenarios()
    elif args.action == "inject":
        asyncio.run(inject_fault(args.scenario))
    elif args.action == "recover":
        asyncio.run(recover_fault(args.scenario))
    elif args.action == "reset":
        asyncio.run(reset_all())
