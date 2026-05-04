import time
import asyncio
import httpx
import subprocess
from models import (
    ActionPlan,
    ActionItem,
    ActionType,
    ActionResult,
    ControllerMode,
)
from policy_engine import is_log_only_plan

# ── Service actuator URLs (matches services.yaml) ────────────────────────────
SERVICE_ADMIN_URLS = {
    "frontend-service": "http://frontend-service:8001",
    "backend-service": "http://backend-service:8002",
    "db-service": "http://db-service:8003",
}


# ── Main execute entry point ──────────────────────────────────────────────────
async def execute_action_plan(plan: ActionPlan) -> list[ActionResult]:
    """
    Executes all actions in an ActionPlan sequentially.
    This is the Execute phase of MAPE-K loop.

    For each ActionItem:
    - LOG_ONLY   → skip execution, record as success
    - RESTART    → docker restart via subprocess
    - HTTP actions → POST to service admin endpoint
    - ESCALATE   → log critical alert

    Returns list of ActionResult for each action.
    Written to knowledge_store by controller/main.py.
    """

    # LOG_ONLY plan — skip all execution
    if is_log_only_plan(plan):
        print(
            f"[actuator] 📋 Plan {plan.incident_id} is LOG_ONLY "
            f"(SLO OK in SLO_AWARE mode). No execution.",
            flush=True,
        )
        return [
            ActionResult(
                incident_id=plan.incident_id,
                action=ActionType.LOG_ONLY,
                target=plan.service_id,
                start_time=time.time(),
                end_time=time.time(),
                success=True,
                result_msg="LOG_ONLY — SLO is OK, no action needed.",
                mode=plan.mode,
            )
        ]

    results = []
    for action_item in plan.actions:
        result = await _execute_single_action(action_item, plan)
        results.append(result)
        # Small gap between actions for stability
        await asyncio.sleep(0.5)

    return results


# ── Single action executor ────────────────────────────────────────────────────
async def _execute_single_action(
    action: ActionItem,
    plan: ActionPlan,
) -> ActionResult:
    """
    Routes a single ActionItem to the correct executor function.
    """
    start = time.time()

    print(
        f"[actuator] ⚡ Executing {action.action.value} " f"on {action.target} ...",
        flush=True,
    )

    try:
        if action.action == ActionType.RESTART:
            success, msg = await _execute_restart(action.target)

        elif action.action == ActionType.DEGRADE:
            success, msg = await _execute_degrade(action.target, enable=True)

        elif action.action == ActionType.RESTORE_DEGRADE:
            success, msg = await _execute_degrade(action.target, enable=False)

        elif action.action == ActionType.INCREASE_CAPACITY:
            success, msg = await _execute_set_concurrency(action.target, limit=100)

        elif action.action == ActionType.DECREASE_CAPACITY:
            success, msg = await _execute_set_concurrency(action.target, limit=50)

        elif action.action == ActionType.REPLICA_DB:
            success, msg = await _execute_replica_db(action.target)

        elif action.action == ActionType.REROUTE_TRAFFIC:
            target_url = action.params.get("target_url", "")
            success, msg = await _execute_reroute(action.target, target_url)

        elif action.action == ActionType.ESCALATE:
            success, msg = _execute_escalate(action.target, plan)

        elif action.action == ActionType.LOG_ONLY:
            success, msg = True, "LOG_ONLY — no execution."

        else:
            success, msg = False, f"Unknown action type: {action.action.value}"

    except Exception as e:
        success = False
        msg = f"Unexpected error executing {action.action.value}: {str(e)}"

    end = time.time()
    duration = round((end - start) * 1000, 2)

    status_icon = "✅" if success else "❌"
    print(
        f"[actuator] {status_icon} {action.action.value} on {action.target} "
        f"→ {msg} ({duration}ms)",
        flush=True,
    )

    return ActionResult(
        incident_id=plan.incident_id,
        action=action.action,
        target=action.target,
        start_time=start,
        end_time=end,
        success=success,
        result_msg=msg,
        mode=plan.mode,
    )


# ── EXECUTOR 1: Docker Restart ────────────────────────────────────────────────
async def _execute_restart(container_name: str) -> tuple[bool, str]:
    """
    Restarts a Docker container by name.
    Uses subprocess to call 'docker restart <container>'.
    Docker socket is mounted in controller container (see docker-compose.yml).
    Waits up to 10s for container to come back healthy.
    """
    try:
        # Run docker restart in thread pool (blocking call)
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                ["docker", "restart", container_name],
                capture_output=True,
                text=True,
                timeout=30,
            ),
        )

        if result.returncode != 0:
            return False, f"docker restart failed: {result.stderr.strip()}"

        # Wait for service to come back (poll health endpoint)
        recovered = await _wait_for_recovery(container_name, max_wait_sec=30)
        if recovered:
            return True, f"Container {container_name} restarted and healthy."
        else:
            return True, f"Container {container_name} restarted (health check timeout)."

    except subprocess.TimeoutExpired:
        return False, f"docker restart {container_name} timed out."
    except FileNotFoundError:
        return False, "docker CLI not found in container PATH."
    except Exception as e:
        return False, f"Restart failed: {str(e)}"


# ── EXECUTOR 2: Degrade / Restore Degrade ────────────────────────────────────
async def _execute_degrade(
    service_id: str,
    enable: bool,
) -> tuple[bool, str]:
    """
    Calls /admin/degrade on frontend-service.
    enable=True  → DEGRADE action (skip backend calls)
    enable=False → RESTORE_DEGRADE action (back to normal)
    """
    base_url = SERVICE_ADMIN_URLS.get(service_id, "")
    if not base_url:
        return False, f"No URL configured for {service_id}"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base_url}/admin/degrade",
                params={"enable": str(enable).lower()},
            )
            resp.raise_for_status()
            action = "enabled" if enable else "disabled"
            return True, f"Degrade mode {action} on {service_id}."
    except Exception as e:
        return False, f"Degrade call failed: {str(e)}"


# ── EXECUTOR 3: Set Concurrency Limit ────────────────────────────────────────
async def _execute_set_concurrency(
    service_id: str,
    limit: int,
) -> tuple[bool, str]:
    """
    Calls /admin/concurrency on backend-service.
    limit=100 → INCREASE_CAPACITY
    limit=50  → DECREASE_CAPACITY (back to default)
    """
    base_url = SERVICE_ADMIN_URLS.get(service_id, "")
    if not base_url:
        return False, f"No URL configured for {service_id}"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base_url}/admin/concurrency",
                params={"limit": limit},
            )
            resp.raise_for_status()
            return True, f"Concurrency limit set to {limit} on {service_id}."
    except Exception as e:
        return False, f"Concurrency call failed: {str(e)}"


# ── EXECUTOR 4: Replica DB Switch ────────────────────────────────────────────
async def _execute_replica_db(service_id: str) -> tuple[bool, str]:
    """
    Calls /admin/switch-db on backend-service.
    Switches DB calls from crashed primary to replica (same db-service port).
    In real system this would point to a separate replica.
    For this experiment replica_url points back to db-service
    (controller restarts it first, then switches).
    """
    base_url = SERVICE_ADMIN_URLS.get(service_id, "")
    if not base_url:
        return False, f"No URL configured for {service_id}"

    # Replica URL — in experiment this is the same db-service
    # (simulates replica at same address after restart)
    replica_url = "http://db-service:8003"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base_url}/admin/switch-db",
                params={
                    "use_replica": "true",
                    "replica_url": replica_url,
                },
            )
            resp.raise_for_status()
            return True, f"Backend switched to DB replica at {replica_url}."
    except Exception as e:
        return False, f"Replica DB switch failed: {str(e)}"


# ── EXECUTOR 5: Reroute Traffic ───────────────────────────────────────────────
async def _execute_reroute(
    service_id: str,
    target_url: str,
) -> tuple[bool, str]:
    """
    Calls /admin/reroute on frontend-service.
    Switches backend URL to a different endpoint.
    """
    base_url = SERVICE_ADMIN_URLS.get(service_id, "")
    if not base_url:
        return False, f"No URL configured for {service_id}"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base_url}/admin/reroute",
                params={"target_url": target_url},
            )
            resp.raise_for_status()
            return True, f"Traffic rerouted to {target_url} on {service_id}."
    except Exception as e:
        return False, f"Reroute call failed: {str(e)}"


# ── EXECUTOR 6: Escalate ──────────────────────────────────────────────────────
def _execute_escalate(
    service_id: str,
    plan: ActionPlan,
) -> tuple[bool, str]:
    """
    Logs a critical escalation alert.
    In production this would page on-call engineer.
    For experiment: logged to knowledge_store as ESCALATION event.
    Fires when RESTART has been tried 3+ times without recovery.
    """
    msg = (
        f"🚨 ESCALATION: {service_id} failed to recover after repeated attempts. "
        f"Incident {plan.incident_id}. Manual intervention required."
    )
    print(f"[actuator] {msg}", flush=True)
    return True, msg


# ── Health recovery waiter ────────────────────────────────────────────────────
async def _wait_for_recovery(
    service_id: str,
    max_wait_sec: int = 30,
) -> bool:
    """
    Polls /health endpoint after restart until service responds.
    Returns True if service recovers within max_wait_sec.
    """
    base_url = SERVICE_ADMIN_URLS.get(service_id, "")
    if not base_url:
        return False

    deadline = time.time() + max_wait_sec

    while time.time() < deadline:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{base_url}/health")
                if resp.status_code == 200:
                    print(
                        f"[actuator] ✅ {service_id} healthy after restart.",
                        flush=True,
                    )
                    return True
        except Exception:
            pass
        await asyncio.sleep(2)

    print(
        f"[actuator] ⏰ {service_id} did not recover within {max_wait_sec}s.",
        flush=True,
    )
    return False


# ── Reset all service states (between experiments) ───────────────────────────
async def reset_all_service_states():
    """
    Calls /admin/reset on all services.
    Called by experiment_runner.py between runs.
    Ensures clean state: no degrade, default concurrency, no slow mode.
    """
    reset_endpoints = [
        ("frontend-service", "/admin/degrade", {"enable": "false"}),
        ("backend-service", "/admin/reset", {}),
        ("db-service", "/admin/reset", {}),
    ]

    for service_id, endpoint, params in reset_endpoints:
        base_url = SERVICE_ADMIN_URLS.get(service_id, "")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(f"{base_url}{endpoint}", params=params)
            print(f"[actuator] 🔄 Reset {service_id}", flush=True)
        except Exception as e:
            print(f"[actuator] ⚠️  Reset {service_id} failed: {e}", flush=True)
