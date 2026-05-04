import os
import time
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="Frontend Service", version="1.0.0")

# ── Runtime state flags ──────────────────────────────────────────────────────
DEGRADED = False          # set True by DEGRADE actuator action
REROUTED = False          # set True by REROUTE_TRAFFIC actuator action

BACKEND_URL = os.getenv("BACKEND_SERVICE_URL", "http://localhost:8002")

# ── Request / Response models ─────────────────────────────────────────────────
class OperationRequest(BaseModel):
    user_id: str
    amount: float
    operation_type: str = "transaction"

class OperationResponse(BaseModel):
    status: str
    user_id: str
    amount: float
    message: str
    latency_ms: float
    degraded: bool = False

class HealthResponse(BaseModel):
    service: str
    status: str
    backend_reachable: bool
    latency_ms: float
    degraded: bool


# ── Main operation endpoint ───────────────────────────────────────────────────
@app.post("/op", response_model=OperationResponse)
async def perform_operation(request: OperationRequest):
    """
    Main user-facing transaction endpoint.
    Calls backend /process to complete the operation.
    In DEGRADED mode: skips backend call, returns simplified response.
    """
    start = time.time()

    # DEGRADED mode — skip backend, return lightweight response
    if DEGRADED:
        latency = round((time.time() - start) * 1000, 2)
        return OperationResponse(
            status="degraded",
            user_id=request.user_id,
            amount=request.amount,
            message="Service running in degraded mode. Limited functionality.",
            latency_ms=latency,
            degraded=True,
        )

    # Normal mode — call backend
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                f"{BACKEND_URL}/process",
                json={
                    "user_id": request.user_id,
                    "amount": request.amount,
                    "operation_type": request.operation_type,
                },
            )
            response.raise_for_status()
            backend_data = response.json()

    except httpx.TimeoutException:
        latency = round((time.time() - start) * 1000, 2)
        raise HTTPException(
            status_code=504,
            detail=f"Backend timeout after {latency}ms",
        )
    except httpx.HTTPStatusError as e:
        latency = round((time.time() - start) * 1000, 2)
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Backend returned error: {e.response.text}",
        )
    except Exception as e:
        latency = round((time.time() - start) * 1000, 2)
        raise HTTPException(
            status_code=503,
            detail=f"Backend unreachable: {str(e)}",
        )

    latency = round((time.time() - start) * 1000, 2)
    return OperationResponse(
        status="success",
        user_id=request.user_id,
        amount=request.amount,
        message=backend_data.get("message", "Operation completed"),
        latency_ms=latency,
        degraded=False,
    )


# ── Health check endpoint ─────────────────────────────────────────────────────
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """
    Full chain health check.
    Tests: frontend alive + backend reachable.
    Used by controller metrics.py every poll cycle.
    """
    start = time.time()
    backend_reachable = False

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{BACKEND_URL}/health")
            backend_reachable = resp.status_code == 200
    except Exception:
        backend_reachable = False

    latency = round((time.time() - start) * 1000, 2)

    return HealthResponse(
        service="frontend-service",
        status="healthy" if backend_reachable else "degraded",
        backend_reachable=backend_reachable,
        latency_ms=latency,
        degraded=DEGRADED,
    )


# ── Admin endpoints (used by actuator.py) ────────────────────────────────────
@app.post("/admin/degrade")
async def set_degrade(enable: bool = True):
    """
    DEGRADE action — called by controller actuator.py.
    When enabled: /op skips backend and returns lightweight response.
    Protects backend from overload when it is saturated.
    """
    global DEGRADED
    DEGRADED = enable
    return {
        "status": "ok",
        "degraded": DEGRADED,
        "message": f"Degrade mode {'enabled' if enable else 'disabled'}",
    }


@app.post("/admin/reroute")
async def set_reroute(target_url: str = ""):
    """
    REROUTE_TRAFFIC action — called by controller actuator.py.
    Switches backend URL to a replica or backup endpoint.
    """
    global BACKEND_URL, REROUTED
    if target_url:
        BACKEND_URL = target_url
        REROUTED = True
        return {
            "status": "ok",
            "rerouted": True,
            "new_backend_url": BACKEND_URL,
            "message": f"Traffic rerouted to {target_url}",
        }
    else:
        # Reset to default
        BACKEND_URL = os.getenv("BACKEND_SERVICE_URL", "http://backend-service:8002")
        REROUTED = False
        return {
            "status": "ok",
            "rerouted": False,
            "new_backend_url": BACKEND_URL,
            "message": "Reroute cleared, back to primary backend",
        }


# ── Status endpoint ───────────────────────────────────────────────────────────
@app.get("/status")
async def get_status():
    """
    Returns current runtime state of this service.
    Useful for debugging during experiments.
    """
    return {
        "service": "frontend-service",
        "port": 8001,
        "degraded": DEGRADED,
        "rerouted": REROUTED,
        "backend_url": BACKEND_URL,
    }


# ── Root ──────────────────────────────────────────────────────────────────────
@app.get("/")
async def root():
    return {"service": "frontend-service", "status": "running", "version": "1.0.0"}
