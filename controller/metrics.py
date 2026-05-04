import os
import time
import httpx
import asyncio
from collections import defaultdict, deque
from dotenv import load_dotenv
from models import MetricSnapshot

load_dotenv()

# ── Service URL config (loaded from .env / docker-compose environment) ────────
SERVICE_URLS = {
    "frontend-service": os.getenv(
        "FRONTEND_SERVICE_URL", "http://frontend-service:8001"
    ),
    "backend-service": os.getenv("BACKEND_SERVICE_URL", "http://backend-service:8002"),
    "db-service": os.getenv("DB_SERVICE_URL", "http://db-service:8003"),
}

# ── Rolling window storage ─────────────────────────────────────────────────────
# Stores last N seconds of MetricSnapshots per service
# Used by slo_calculator.py to compute p95 latency, error rate, availability
METRICS_WINDOW_SEC = int(os.getenv("CONTROLLER_METRICS_WINDOW_SEC", "30"))
_metrics_store: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))


# ── Single service health poll ─────────────────────────────────────────────────
async def poll_service_health(service_id: str, url: str) -> MetricSnapshot:
    """
    Polls /health endpoint of one service.
    Records latency, success/fail, and any extra fields from response.
    Returns MetricSnapshot regardless of outcome (failure = success:False).
    """
    start = time.time()
    health_url = f"{url}/health"

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(health_url)
            latency_ms = round((time.time() - start) * 1000, 2)
            success = response.status_code == 200

            # Parse extra fields if available
            extra = {}
            try:
                data = response.json()
                extra["active_requests"] = data.get("active_requests")
                extra["max_concurrency"] = data.get("max_concurrency")
                extra["db_reachable"] = data.get("db_reachable")
                extra["backend_reachable"] = data.get("backend_reachable")
                extra["slow_mode"] = data.get("slow_mode")
            except Exception:
                pass

            return MetricSnapshot(
                service_id=service_id,
                timestamp=time.time(),
                latency_ms=latency_ms,
                success=success,
                status_code=response.status_code,
                **extra,
            )

    except httpx.TimeoutException:
        latency_ms = round((time.time() - start) * 1000, 2)
        return MetricSnapshot(
            service_id=service_id,
            timestamp=time.time(),
            latency_ms=latency_ms,
            success=False,
            status_code=0,
        )

    except Exception:
        latency_ms = round((time.time() - start) * 1000, 2)
        return MetricSnapshot(
            service_id=service_id,
            timestamp=time.time(),
            latency_ms=latency_ms,
            success=False,
            status_code=0,
        )


# ── Poll all services in parallel ─────────────────────────────────────────────
async def poll_all_services() -> dict[str, MetricSnapshot]:
    """
    Polls all 3 services simultaneously (parallel async calls).
    Stores each result in the rolling window.
    Returns dict of service_id → latest MetricSnapshot.
    Called by controller/main.py every CONTROLLER_POLL_INTERVAL_SEC.
    """
    tasks = [
        poll_service_health(service_id, url) for service_id, url in SERVICE_URLS.items()
    ]

    snapshots = await asyncio.gather(*tasks)
    latest = {}

    for snapshot in snapshots:
        # Add to rolling window
        _metrics_store[snapshot.service_id].append(snapshot)
        latest[snapshot.service_id] = snapshot

    return latest


# ── Get rolling window for a service ──────────────────────────────────────────
def get_metrics_window(service_id: str) -> list[MetricSnapshot]:
    """
    Returns all MetricSnapshots within the last METRICS_WINDOW_SEC seconds.
    Used by slo_calculator.py to compute p95, error rate, availability.
    """
    now = time.time()
    cutoff = now - METRICS_WINDOW_SEC

    return [m for m in _metrics_store[service_id] if m.timestamp >= cutoff]


# ── Get latest single snapshot ─────────────────────────────────────────────────
def get_latest_snapshot(service_id: str) -> MetricSnapshot | None:
    """
    Returns the most recent MetricSnapshot for a service.
    Used by incident_detector.py for SERVICE_CRASH detection
    (checks last 3 consecutive failures).
    """
    window = _metrics_store[service_id]
    if not window:
        return None
    return window[-1]


# ── Get last N snapshots ───────────────────────────────────────────────────────
def get_last_n_snapshots(service_id: str, n: int) -> list[MetricSnapshot]:
    """
    Returns last N snapshots for a service.
    Used by incident_detector.py for consecutive failure detection.
    e.g. get_last_n_snapshots("backend-service", 3)
    → checks if last 3 polls all failed → SERVICE_CRASH
    """
    window = list(_metrics_store[service_id])
    return window[-n:] if len(window) >= n else window


# ── Compute p95 latency from window ───────────────────────────────────────────
def compute_p95_latency(snapshots: list[MetricSnapshot]) -> float:
    """
    Computes p95 latency from a list of snapshots.
    p95 = 95th percentile of all latency_ms values.
    Used by slo_calculator.py.
    Returns 0.0 if no snapshots.
    """
    if not snapshots:
        return 0.0

    latencies = sorted([s.latency_ms for s in snapshots])
    index = int(len(latencies) * 0.95)
    index = min(index, len(latencies) - 1)
    return round(latencies[index], 2)


# ── Compute error rate from window ────────────────────────────────────────────
def compute_error_rate(snapshots: list[MetricSnapshot]) -> float:
    """
    Computes error rate percentage from a list of snapshots.
    error_rate = (failed_requests / total_requests) * 100
    Used by slo_calculator.py.
    Returns 0.0 if no snapshots.
    """
    if not snapshots:
        return 0.0

    total = len(snapshots)
    failed = sum(1 for s in snapshots if not s.success)
    return round((failed / total) * 100, 2)


# ── Compute availability from window ──────────────────────────────────────────
def compute_availability(snapshots: list[MetricSnapshot]) -> float:
    """
    Computes availability percentage from a list of snapshots.
    availability = (successful_requests / total_requests) * 100
    Used by slo_calculator.py.
    Returns 100.0 if no snapshots (assume healthy).
    """
    if not snapshots:
        return 100.0

    total = len(snapshots)
    successful = sum(1 for s in snapshots if s.success)
    return round((successful / total) * 100, 2)


# ── Clear metrics window (used between experiments) ───────────────────────────
def clear_metrics_store():
    """
    Clears all stored metrics.
    Called by experiment_runner.py between runs to avoid
    previous experiment data contaminating next run.
    """
    _metrics_store.clear()
    print("[metrics] Metrics store cleared.", flush=True)


# ── Debug print ───────────────────────────────────────────────────────────────
def print_metrics_summary():
    """
    Prints a summary of current metrics window.
    Used for debugging during development.
    """
    for service_id in SERVICE_URLS:
        window = get_metrics_window(service_id)
        if window:
            p95 = compute_p95_latency(window)
            err = compute_error_rate(window)
            avail = compute_availability(window)
            latest = get_latest_snapshot(service_id)
            status = "✅" if latest and latest.success else "❌"
            print(
                f"[metrics] {status} {service_id:<20} "
                f"p95={p95:>7.1f}ms  "
                f"err={err:>5.1f}%  "
                f"avail={avail:>6.1f}%  "
                f"window={len(window)} samples",
                flush=True,
            )
        else:
            print(f"[metrics] ⏳ {service_id:<20} no data yet", flush=True)
