from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum
import time


# ── ENUMS ─────────────────────────────────────────────────────────────────────


class SLOState(str, Enum):
    """
    SLO state for each service.
    Computed by slo_calculator.py every poll cycle.
    OK         → metrics within SLO bounds
    AT_RISK    → metrics approaching SLO limit (at_risk_thresholds)
    VIOLATED   → metrics exceeded SLO target
    """

    OK = "OK"
    AT_RISK = "AT_RISK"
    VIOLATED = "VIOLATED"


class ServicePriority(str, Enum):
    """
    Priority of each service.
    Loaded from services.yaml.
    Used by policy_engine to decide HOW aggressively to respond.
    """

    CRITICAL = "critical"
    CRITICAL_DEPENDENCY = "critical_dependency"
    IMPORTANT = "important"
    OPTIONAL = "optional"


class IncidentType(str, Enum):
    """
    All incident types the incident_detector.py can fire.
    Each maps to specific detection logic.
    """

    SERVICE_CRASH = "SERVICE_CRASH"
    RESOURCE_SATURATION = "RESOURCE_SATURATION"
    LATENCY_SPIKE = "LATENCY_SPIKE"
    ERROR_BURST = "ERROR_BURST"
    NETWORK_DEGRADATION = "NETWORK_DEGRADATION"
    LOW_UTILIZATION = "LOW_UTILIZATION"
    SERVICE_RECOVERED = "SERVICE_RECOVERED"


class ActionType(str, Enum):
    """
    All abstract actions actuator.py can execute.
    These map to real Docker/HTTP calls in actuator.py.
    """

    RESTART = "RESTART"
    INCREASE_CAPACITY = "INCREASE_CAPACITY"
    DECREASE_CAPACITY = "DECREASE_CAPACITY"
    DEGRADE = "DEGRADE"
    RESTORE_DEGRADE = "RESTORE_DEGRADE"
    REROUTE_TRAFFIC = "REROUTE_TRAFFIC"
    REPLICA_DB = "REPLICA_DB"
    ESCALATE = "ESCALATE"
    LOG_ONLY = "LOG_ONLY"


class ControllerMode(str, Enum):
    """
    Controller operating mode.
    Set via CONTROLLER_MODE env var in .env
    MANUAL      → monitor + log only, no actions executed
    METRIC_ONLY → acts on thresholds, ignores SLO state and priority
    SLO_AWARE   → full policy engine with SLO + priority
    """

    MANUAL = "manual"
    METRIC_ONLY = "metric_only"
    SLO_AWARE = "slo_aware"


class EventType(str, Enum):
    """
    Event types written to controller_log.csv by knowledge_store.py.
    """

    METRIC_COLLECTED = "metric_collected"
    SLO_STATE_CHANGED = "slo_state_changed"
    INCIDENT_DETECTED = "incident_detected"
    ACTION_PLANNED = "action_planned"
    ACTION_EXECUTED = "action_executed"
    ACTION_FAILED = "action_failed"
    SLO_RESTORED = "slo_restored"
    ESCALATION = "escalation"


# ── CORE DATA MODELS ──────────────────────────────────────────────────────────


class MetricSnapshot(BaseModel):
    """
    Single health check result for one service at one point in time.
    Produced by metrics.py every poll cycle.
    Stored in rolling window for p95 calculation.
    """

    service_id: str
    timestamp: float = Field(default_factory=time.time)
    latency_ms: float  # response time of /health call
    success: bool  # True if status code 200
    status_code: int = 200
    # Optional fields from richer health responses
    active_requests: Optional[int] = None
    max_concurrency: Optional[int] = None
    db_reachable: Optional[bool] = None
    backend_reachable: Optional[bool] = None
    slow_mode: Optional[bool] = None


class ServiceSLOState(BaseModel):
    """
    Computed SLO state for one service.
    Produced by slo_calculator.py from a window of MetricSnapshots.
    This is the input to incident_detector.py.
    """

    service_id: str
    priority: ServicePriority
    tier: int
    slo_state: SLOState
    timestamp: float = Field(default_factory=time.time)

    # Computed metrics over rolling window
    p95_latency_ms: float
    error_rate_pct: float
    availability_pct: float

    # SLO targets (loaded from services.yaml)
    slo_max_latency_ms: float
    slo_max_error_rate: float
    slo_min_availability: float

    # What specifically is violated
    violations: list[str] = []  # e.g. ["latency_violation", "error_violation"]
    previous_slo_state: Optional[SLOState] = None


class Incident(BaseModel):
    """
    A detected fault event.
    Produced by incident_detector.py.
    Input to policy_engine.py.
    timestamp stored in knowledge_store for MTTD calculation.
    """

    incident_id: str  # unique ID e.g. "inc-001"
    service_id: str
    incident_type: IncidentType
    slo_state: SLOState
    priority: ServicePriority
    tier: int
    detection_time: float = Field(default_factory=time.time)
    description: str = ""

    # For cascade tracking
    affected_services: list[str] = []

    # Repeat tracking — used for ESCALATE logic
    repeat_count: int = 0


class ActionItem(BaseModel):
    """
    Single action inside an ActionPlan.
    """

    action: ActionType
    target: str  # service_id to act on
    params: dict = {}  # extra params if needed


class ActionPlan(BaseModel):
    """
    Ordered list of actions for one incident.
    Produced by policy_engine.py.
    Consumed by actuator.py.
    """

    incident_id: str
    service_id: str
    policy_id: str  # which policy rule matched
    actions: list[ActionItem]
    reasoning: str = ""  # human-readable explanation (explainability)
    timestamp: float = Field(default_factory=time.time)
    mode: ControllerMode


class ActionResult(BaseModel):
    """
    Result of executing one action.
    Produced by actuator.py.
    Written to knowledge_store.
    Used to compute MTTR.
    """

    incident_id: str
    action: ActionType
    target: str
    start_time: float = Field(default_factory=time.time)
    end_time: Optional[float] = None
    success: bool = False
    result_msg: str = ""
    mode: ControllerMode


class KnowledgeEvent(BaseModel):
    """
    Single row written to controller_log.csv by knowledge_store.py.
    Every event in the system is recorded as a KnowledgeEvent.
    This is the source of MTTD, MTTR, SLO violation time for paper.
    """

    timestamp: float = Field(default_factory=time.time)
    event_type: EventType
    service_id: str
    mode: ControllerMode

    # Incident fields
    incident_id: Optional[str] = None
    incident_type: Optional[IncidentType] = None
    slo_state: Optional[SLOState] = None
    priority: Optional[ServicePriority] = None

    # Metric fields
    p95_latency_ms: Optional[float] = None
    error_rate_pct: Optional[float] = None
    availability_pct: Optional[float] = None

    # Action fields
    action: Optional[ActionType] = None
    action_target: Optional[str] = None
    action_success: Optional[bool] = None

    # Free text
    description: Optional[str] = None
