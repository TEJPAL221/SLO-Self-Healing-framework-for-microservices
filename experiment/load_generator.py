import asyncio
import httpx
import time
import csv
import os
import random
from pathlib import Path
from datetime import datetime

# ── Config ────────────────────────────────────────────────────────────────────
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8001")
DEFAULT_RPS = 2
RESULTS_DIR = Path(__file__).parent.parent / "results"
LOAD_LOG_CSV = RESULTS_DIR / "load_log.csv"

LOAD_LOG_HEADERS = [
    "timestamp",
    "request_id",
    "user_id",
    "amount",
    "status_code",
    "success",
    "latency_ms",
    "response_status",
    "error_msg",
    "mode",
]

TEST_USERS = [
    "user_001",
    "user_002",
    "user_003",
    "user_004",
    "user_005",
]

_running = False
_request_counter = 0
_stats = {
    "total": 0,
    "success": 0,
    "failed": 0,
    "total_latency_ms": 0.0,
}


# ── Init CSV ──────────────────────────────────────────────────────────────────
def _init_load_log():
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if not LOAD_LOG_CSV.exists():
        with open(LOAD_LOG_CSV, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=LOAD_LOG_HEADERS)
            writer.writeheader()


def _append_load_log(row: dict):
    with open(LOAD_LOG_CSV, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LOAD_LOG_HEADERS, extrasaction="ignore")
        writer.writerow(row)


# ── Single request ────────────────────────────────────────────────────────────
async def _send_single_request(
    client: httpx.AsyncClient,
    request_id: int,
    mode: str = "slo_aware",
) -> dict:
    global _stats

    user_id = random.choice(TEST_USERS)
    amount = round(random.uniform(10.0, 500.0), 2)
    start = time.time()

    try:
        response = await client.post(
            f"{FRONTEND_URL}/op",
            json={
                "user_id": user_id,
                "amount": amount,
                "operation_type": "transaction",
            },
            timeout=5.0,
        )
        latency_ms = round((time.time() - start) * 1000, 2)
        success = response.status_code == 200
        status_code = response.status_code
        error_msg = ""

        try:
            body = response.json()
            response_status = body.get("status", "unknown")
        except Exception:
            response_status = "parse_error"

    except httpx.TimeoutException:
        latency_ms = round((time.time() - start) * 1000, 2)
        success = False
        status_code = 0
        response_status = "timeout"
        error_msg = "Request timed out"

    except Exception as e:
        latency_ms = round((time.time() - start) * 1000, 2)
        success = False
        status_code = 0
        response_status = "error"
        error_msg = str(e)

    _stats["total"] += 1
    _stats["total_latency_ms"] += latency_ms
    if success:
        _stats["success"] += 1
    else:
        _stats["failed"] += 1

    result = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "request_id": request_id,
        "user_id": user_id,
        "amount": amount,
        "status_code": status_code,
        "success": success,
        "latency_ms": latency_ms,
        "response_status": response_status,
        "error_msg": error_msg,
        "mode": mode,
    }

    _append_load_log(result)
    return result


# ── Main load loop ────────────────────────────────────────────────────────────
async def run_load(
    duration_sec: int = 300,
    rps: int = DEFAULT_RPS,
    mode: str = "slo_aware",
    print_every: int = 10,
):
    """
    Runs continuous load for duration_sec at rps requests/sec.
    Logs every request to results/load_log.csv.
    """
    global _running, _request_counter, _stats

    _running = True
    _stats = {"total": 0, "success": 0, "failed": 0, "total_latency_ms": 0.0}
    _init_load_log()

    interval = 1.0 / rps
    deadline = time.time() + duration_sec

    print(
        f"[load_generator] 🚀 Starting load: "
        f"{rps} RPS for {duration_sec}s → {FRONTEND_URL}/op",
        flush=True,
    )

    async with httpx.AsyncClient() as client:
        while _running and time.time() < deadline:
            loop_start = time.time()

            _request_counter += 1
            result = await _send_single_request(client, _request_counter, mode)

            icon = "✅" if result["success"] else "❌"
            if _request_counter % print_every == 0:
                avg_latency = (
                    _stats["total_latency_ms"] / _stats["total"]
                    if _stats["total"] > 0
                    else 0
                )
                success_rate = (
                    _stats["success"] / _stats["total"] * 100
                    if _stats["total"] > 0
                    else 0
                )
                print(
                    f"[load_generator] {icon} "
                    f"req#{_request_counter:>5} | "
                    f"status={result['response_status']:<12} | "
                    f"latency={result['latency_ms']:>7.1f}ms | "
                    f"success_rate={success_rate:>5.1f}% | "
                    f"avg={avg_latency:>7.1f}ms",
                    flush=True,
                )
            else:
                print(
                    f"[load_generator] {icon} "
                    f"req#{_request_counter:>5}  "
                    f"{result['latency_ms']:>7.1f}ms  "
                    f"{result['response_status']}",
                    flush=True,
                )

            elapsed = time.time() - loop_start
            sleep_for = max(0, interval - elapsed)
            await asyncio.sleep(sleep_for)

    _running = False
    _print_final_stats(duration_sec, rps, mode)


# ── Stop ──────────────────────────────────────────────────────────────────────
def stop_load():
    global _running
    _running = False
    print("[load_generator] 🛑 Stopped.", flush=True)


def get_stats() -> dict:
    return _stats.copy()


# ── Final stats ───────────────────────────────────────────────────────────────
def _print_final_stats(duration_sec: int, rps: int, mode: str):
    total = _stats["total"]
    success = _stats["success"]
    failed = _stats["failed"]
    avg_lat = _stats["total_latency_ms"] / total if total > 0 else 0
    success_rate = success / total * 100 if total > 0 else 0

    print("\n" + "=" * 55, flush=True)
    print(f"[load_generator] 📊 FINAL STATS", flush=True)
    print(f"  Mode         : {mode}", flush=True)
    print(f"  Duration     : {duration_sec}s at {rps} RPS", flush=True)
    print(f"  Total Reqs   : {total}", flush=True)
    print(f"  Successful   : {success} ({success_rate:.1f}%)", flush=True)
    print(f"  Failed       : {failed}", flush=True)
    print(f"  Avg Latency  : {avg_lat:.1f}ms", flush=True)
    print("=" * 55 + "\n", flush=True)


# ── Standalone run ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Load Generator")
    parser.add_argument(
        "--duration", type=int, default=120, help="Duration in seconds (default: 120)"
    )
    parser.add_argument(
        "--rps", type=int, default=2, help="Requests per second (default: 2)"
    )
    parser.add_argument(
        "--mode",
        type=str,
        default="slo_aware",
        help="Controller mode label (default: slo_aware)",
    )
    args = parser.parse_args()

    asyncio.run(
        run_load(
            duration_sec=args.duration,
            rps=args.rps,
            mode=args.mode,
        )
    )
