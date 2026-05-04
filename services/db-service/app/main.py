import os
import time
import asyncio
import random
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="DB Service", version="1.0.0")

# ── Runtime state flags ───────────────────────────────────────────────────────
SLOW_MODE = os.getenv("DB_SLOW_MODE", "false").lower() == "true"
SLOW_DELAY_MS = 800  # delay injected when SLOW_MODE is True
UNAVAILABLE = False  # set True to simulate full DB outage

# ── In-memory data store (simulates a real DB) ────────────────────────────────
FAKE_DB = {
    "user_001": {
        "record_id": "REC-001",
        "name": "Alice",
        "balance": 5000.0,
        "status": "active",
    },
    "user_002": {
        "record_id": "REC-002",
        "name": "Bob",
        "balance": 3200.0,
        "status": "active",
    },
    "user_003": {
        "record_id": "REC-003",
        "name": "Charlie",
        "balance": 7800.0,
        "status": "active",
    },
    "user_004": {
        "record_id": "REC-004",
        "name": "Diana",
        "balance": 1500.0,
        "status": "suspended",
    },
    "user_005": {
        "record_id": "REC-005",
        "name": "Eve",
        "balance": 9200.0,
        "status": "active",
    },
}


# ── Response models ───────────────────────────────────────────────────────────
class DataResponse(BaseModel):
    record_id: str
    user_id: str
    name: str
    balance: float
    status: str
    latency_ms: float
    slow_mode: bool


class HealthResponse(BaseModel):
    service: str
    status: str
    latency_ms: float
    slow_mode: bool
    unavailable: bool
    total_records: int


# ── Main data endpoint ────────────────────────────────────────────────────────
@app.get("/data", response_model=DataResponse)
async def get_data(user_id: str = "user_001"):
    """
    Main data fetch endpoint.
    Called by backend /process for every transaction.
    In SLOW_MODE: sleeps 800ms to simulate DB latency spike (Scenario 6).
    In UNAVAILABLE mode: returns 503 to simulate DB crash (Scenario 5).
    """
    start = time.time()

    # UNAVAILABLE mode — simulates DB crash (Scenario 5)
    if UNAVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="DB service unavailable. Primary database is down.",
        )

    # SLOW_MODE — simulates DB latency spike (Scenario 6)
    if SLOW_MODE:
        await asyncio.sleep(SLOW_DELAY_MS / 1000)

    # Simulate small natural DB read latency (5–15ms)
    natural_delay = random.uniform(0.005, 0.015)
    await asyncio.sleep(natural_delay)

    # Fetch record
    record = FAKE_DB.get(user_id)
    if not record:
        # Return a default record for unknown users
        record = {
            "record_id": f"REC-{user_id.upper()}",
            "name": "Unknown User",
            "balance": 0.0,
            "status": "unknown",
        }

    latency = round((time.time() - start) * 1000, 2)

    return DataResponse(
        record_id=record["record_id"],
        user_id=user_id,
        name=record["name"],
        balance=record["balance"],
        status=record["status"],
        latency_ms=latency,
        slow_mode=SLOW_MODE,
    )


# ── Health check endpoint ─────────────────────────────────────────────────────
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """
    DB health check.
    Returns status, slow_mode flag, and record count.
    Used by controller metrics.py and backend /health chain check.
    In SLOW_MODE: health check itself will be slow → controller detects LATENCY_SPIKE.
    In UNAVAILABLE: returns 503 → controller detects SERVICE_CRASH.
    """
    start = time.time()

    # UNAVAILABLE mode
    if UNAVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="DB service unavailable.",
        )

    # SLOW_MODE adds delay even to health checks
    if SLOW_MODE:
        await asyncio.sleep(SLOW_DELAY_MS / 1000)

    latency = round((time.time() - start) * 1000, 2)

    return HealthResponse(
        service="db-service",
        status="slow" if SLOW_MODE else "healthy",
        latency_ms=latency,
        slow_mode=SLOW_MODE,
        unavailable=UNAVAILABLE,
        total_records=len(FAKE_DB),
    )


# ── Admin endpoints (used by fault_injector.py + actuator.py) ────────────────
@app.post("/admin/slow-mode")
async def set_slow_mode(enable: bool = True, delay_ms: int = 800):
    """
    SLOW_MODE fault injection — called by fault_injector.py.
    Simulates DB latency spike (Scenario 6 — NETWORK_DEGRADATION).
    Controller will detect LATENCY_SPIKE cascading from DB → backend → frontend.
    """
    global SLOW_MODE, SLOW_DELAY_MS
    SLOW_MODE = enable
    SLOW_DELAY_MS = delay_ms
    return {
        "status": "ok",
        "slow_mode": SLOW_MODE,
        "delay_ms": SLOW_DELAY_MS,
        "message": f"Slow mode {'enabled' if enable else 'disabled'} with {delay_ms}ms delay",
    }


@app.post("/admin/unavailable")
async def set_unavailable(enable: bool = True):
    """
    UNAVAILABLE fault injection — called by fault_injector.py.
    Simulates full DB outage (Scenario 5 — DB_PRIMARY_FAILURE).
    Controller will detect SERVICE_CRASH cascade and trigger REPLICA_DB action.
    Note: In real Scenario 5, we stop the container entirely via Docker.
    This endpoint is the soft version for testing without Docker stop.
    """
    global UNAVAILABLE
    UNAVAILABLE = enable
    return {
        "status": "ok",
        "unavailable": UNAVAILABLE,
        "message": f"DB unavailable mode {'enabled' if enable else 'disabled'}",
    }


@app.post("/admin/reset")
async def reset_state():
    """
    Resets all DB runtime flags to defaults.
    Called by experiment_runner.py between experiment runs.
    """
    global SLOW_MODE, UNAVAILABLE, SLOW_DELAY_MS
    SLOW_MODE = False
    UNAVAILABLE = False
    SLOW_DELAY_MS = 800
    return {
        "status": "ok",
        "message": "DB state fully reset to defaults",
    }


@app.post("/admin/add-record")
async def add_record(user_id: str, name: str, balance: float = 0.0):
    """
    Add a record to the in-memory DB.
    Useful for experiment setup.
    """
    record_id = f"REC-{user_id.upper()}"
    FAKE_DB[user_id] = {
        "record_id": record_id,
        "name": name,
        "balance": balance,
        "status": "active",
    }
    return {
        "status": "ok",
        "record_id": record_id,
        "message": f"Record added for {user_id}",
    }


# ── Status endpoint ───────────────────────────────────────────────────────────
@app.get("/status")
async def get_status():
    """
    Returns full runtime state of DB service.
    Useful for debugging during experiments.
    """
    return {
        "service": "db-service",
        "port": 8003,
        "slow_mode": SLOW_MODE,
        "slow_delay_ms": SLOW_DELAY_MS,
        "unavailable": UNAVAILABLE,
        "total_records": len(FAKE_DB),
        "records": list(FAKE_DB.keys()),
    }


# ── Root ──────────────────────────────────────────────────────────────────────
@app.get("/")
async def root():
    return {"service": "db-service", "status": "running", "version": "1.0.0"}
