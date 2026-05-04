import os
import time
import asyncio
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="Backend Service", version="1.0.0")

# ── Runtime state flags ───────────────────────────────────────────────────────
MAX_CONCURRENCY = 50          # lowered by /admin/concurrency to simulate saturation
active_requests = 0           # live counter of in-flight requests
DB_URL = os.getenv("DB_SERVICE_URL", "http://localhost:8003")
DB_REPLICA_URL = ""           # set by /admin/switch-db when replica is activated
USE_REPLICA = False           # flag to switch between primary and replica DB


# ── Request / Response models ─────────────────────────────────────────────────
class ProcessRequest(BaseModel):
    user_id: str
    amount: float
    operation_type: str = "transaction"

class ProcessResponse(BaseModel):
    status: str
    user_id: str
    amount: float
    message: str
    latency_ms: float
    db_used: str

class HealthResponse(BaseModel):
    service: str
    status: str
    db_reachable: bool
    latency_ms: float
    active_requests: int
    max_concurrency: int
    using_replica: bool


# ── Main process endpoint ─────────────────────────────────────────────────────
@app.post("/process", response_model=ProcessResponse)
async def process_operation(request: ProcessRequest):
    """
    Core processing endpoint.
    Called by frontend /op.
    Calls db /data to fetch records.
    Simulates real CPU work with asyncio.sleep.
    Respects MAX_CONCURRENCY limit — rejects if exceeded.
    """
    global active_requests

    # Concurrency gate — simulates saturation when limit is hit
    if active_requests >= MAX_CONCURRENCY:
        raise HTTPException(
            status_code=503,
            detail=f"Service saturated. Max concurrency {MAX_CONCURRENCY} reached.",
        )

    active_requests += 1
    start = time.time()

    try:
        # Simulated processing work (10ms baseline)
        await asyncio.sleep(0.01)

        # Pick DB URL — primary or replica
        current_db_url = DB_REPLICA_URL if USE_REPLICA else DB_URL

        # Call DB service
        async with httpx.AsyncClient(timeout=5.0) as client:
            db_response = await client.get(
                f"{current_db_url}/data",
                params={"user_id": request.user_id},
            )
            db_response.raise_for_status()
            db_data = db_response.json()

    except httpx.TimeoutException:
        latency = round((time.time() - start) * 1000, 2)
        active_requests -= 1
        raise HTTPException(
            status_code=504,
            detail=f"DB timeout after {latency}ms",
        )
    except httpx.HTTPStatusError as e:
        latency = round((time.time() - start) * 1000, 2)
        active_requests -= 1
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"DB returned error: {e.response.text}",
        )
    except Exception as e:
        latency = round((time.time() - start) * 1000, 2)
        active_requests -= 1
        raise HTTPException(
            status_code=503,
            detail=f"DB unreachable: {str(e)}",
        )

    active_requests -= 1
    latency = round((time.time() - start) * 1000, 2)

    return ProcessResponse(
        status="success",
        user_id=request.user_id,
        amount=request.amount,
        message=f"Processed {request.operation_type} for user {request.user_id}. DB record: {db_data.get('record_id', 'N/A')}",
        latency_ms=latency,
        db_used="replica" if USE_REPLICA else "primary",
    )


# ── Health check endpoint ─────────────────────────────────────────────────────
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """
    Full chain health check.
    Tests: backend alive + DB reachable.
    Used by controller metrics.py every poll cycle.
    """
    start = time.time()
    db_reachable = False

    try:
        current_db_url = DB_REPLICA_URL if USE_REPLICA else DB_URL
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{current_db_url}/health")
            db_reachable = resp.status_code == 200
    except Exception:
        db_reachable = False

    latency = round((time.time() - start) * 1000, 2)

    return HealthResponse(
        service="backend-service",
        status="healthy" if db_reachable else "degraded",
        db_reachable=db_reachable,
        latency_ms=latency,
        active_requests=active_requests,
        max_concurrency=MAX_CONCURRENCY,
        using_replica=USE_REPLICA,
    )


# ── Admin endpoints (used by actuator.py) ────────────────────────────────────
@app.post("/admin/concurrency")
async def set_concurrency(limit: int = 50):
    """
    RESOURCE_SATURATION simulation.
    Called by fault_injector.py to lower concurrency limit.
    When limit is low + load is high → SERVICE_SATURATION incident fires.
    Also called by actuator.py INCREASE_CAPACITY to raise limit back.
    """
    global MAX_CONCURRENCY
    MAX_CONCURRENCY = limit
    return {
        "status": "ok",
        "max_concurrency": MAX_CONCURRENCY,
        "message": f"Concurrency limit set to {limit}",
    }


@app.post("/admin/switch-db")
async def switch_db(replica_url: str = "", use_replica: bool = False):
    """
    REPLICA_DB action — called by controller actuator.py.
    Switches DB endpoint to replica when primary DB is down.
    Pass use_replica=False to switch back to primary.
    """
    global DB_REPLICA_URL, USE_REPLICA
    if use_replica and replica_url:
        DB_REPLICA_URL = replica_url
        USE_REPLICA = True
        return {
            "status": "ok",
            "using_replica": True,
            "replica_url": DB_REPLICA_URL,
            "message": f"Switched to DB replica at {replica_url}",
        }
    else:
        USE_REPLICA = False
        DB_REPLICA_URL = ""
        return {
            "status": "ok",
            "using_replica": False,
            "message": "Switched back to primary DB",
        }


@app.post("/admin/reset")
async def reset_state():
    """
    Resets all runtime flags to defaults.
    Called by experiment_runner.py between experiment runs.
    """
    global MAX_CONCURRENCY, USE_REPLICA, DB_REPLICA_URL, active_requests
    MAX_CONCURRENCY = 50
    USE_REPLICA = False
    DB_REPLICA_URL = ""
    active_requests = 0
    return {
        "status": "ok",
        "message": "Backend state fully reset to defaults",
    }


# ── Status endpoint ───────────────────────────────────────────────────────────
@app.get("/status")
async def get_status():
    """
    Returns current runtime state.
    Useful for debugging during experiments.
    """
    return {
        "service": "backend-service",
        "port": 8002,
        "max_concurrency": MAX_CONCURRENCY,
        "active_requests": active_requests,
        "db_url": DB_URL,
        "db_replica_url": DB_REPLICA_URL,
        "using_replica": USE_REPLICA,
    }


# ── Root ──────────────────────────────────────────────────────────────────────
@app.get("/")
async def root():
    return {"service": "backend-service", "status": "running", "version": "1.0.0"}
