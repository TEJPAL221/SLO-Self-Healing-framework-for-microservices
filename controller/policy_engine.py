import yaml
import os
from models import (
    Incident,
    IncidentType,
    SLOState,
    ServicePriority,
    ActionPlan,
    ActionItem,
    ActionType,
    ControllerMode,
)

# ── Load policies config once at startup ──────────────────────────────────────
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config", "policies.yaml")


def _load_policies() -> list[dict]:
    with open(CONFIG_PATH, "r") as f:
        data = yaml.safe_load(f)
    policies = data.get("policies", [])
    # Sort by priority_order ascending (lower = higher priority)
    return sorted(policies, key=lambda p: p.get("priority_order", 99))


_policies: list[dict] = _load_policies()


# ── Main plan generation entry point ─────────────────────────────────────────
def generate_action_plan(
    incident: Incident,
    mode: ControllerMode,
) -> ActionPlan | None:
    """
    Matches an incident to the best policy rule and generates an ActionPlan.
    This is the Plan phase of MAPE-K loop.

    Matching logic:
    1. Filter policies valid for current mode
    2. Match incident_type, service_id, slo_state, priority
    3. Pick highest priority matching rule (lowest priority_order)
    4. Build ActionPlan with full reasoning string

    In MANUAL mode → always returns None (no actions)
    In METRIC_ONLY → matches only metric-based rules
    In SLO_AWARE   → matches SLO-aware rules (includes P005 LOG_ONLY)

    Returns None if no matching policy found.
    """

    # MANUAL mode — monitor only, never act
    if mode == ControllerMode.MANUAL:
        print(
            f"[policy_engine] 📋 MANUAL mode — incident {incident.incident_id} "
            f"logged only, no action.",
            flush=True,
        )
        return None

    matched_policy = _find_matching_policy(incident, mode)

    if not matched_policy:
        print(
            f"[policy_engine] ⚠️  No matching policy for "
            f"{incident.incident_type.value} on {incident.service_id} "
            f"(slo={incident.slo_state.value}, mode={mode.value})",
            flush=True,
        )
        return None

    # Build action items
    action_items = _build_action_items(matched_policy, incident)

    # Build human-readable reasoning (explainability)
    reasoning = _build_reasoning(incident, matched_policy, mode, action_items)

    plan = ActionPlan(
        incident_id=incident.incident_id,
        service_id=incident.service_id,
        policy_id=matched_policy["id"],
        actions=action_items,
        reasoning=reasoning,
        mode=mode,
    )

    print(
        f"[policy_engine] 📋 Plan {plan.incident_id} → "
        f"Policy {plan.policy_id} → "
        f"Actions: {[a.action.value for a in plan.actions]}",
        flush=True,
    )
    print(f"[policy_engine]    Reasoning: {reasoning}", flush=True)

    return plan


# ── Policy matcher ────────────────────────────────────────────────────────────
def _find_matching_policy(
    incident: Incident,
    mode: ControllerMode,
) -> dict | None:
    """
    Finds the first (highest priority) policy that matches the incident.
    Matching rules:
    - mode must be in policy's mode list
    - incident_type must match
    - slo_state must match (if specified in policy)
    - service_id must match (if specified in policy)
    - priority must match (if specified in policy)
    """
    for policy in _policies:

        # ── Mode check ─────────────────────────────────────────────────────
        policy_modes = policy.get("mode", [])
        if mode.value not in policy_modes:
            continue

        # ── Match block ────────────────────────────────────────────────────
        match = policy.get("match", {})

        # incident_type check
        policy_incident_types = match.get("incident_type", [])
        if isinstance(policy_incident_types, str):
            policy_incident_types = [policy_incident_types]
        if (
            policy_incident_types
            and incident.incident_type.value not in policy_incident_types
        ):
            continue

        # slo_state check
        policy_slo_states = match.get("slo_state", [])
        if isinstance(policy_slo_states, str):
            policy_slo_states = [policy_slo_states]
        if policy_slo_states and incident.slo_state.value not in policy_slo_states:
            continue

        # service_id check (optional — if not set, matches all)
        policy_service_id = match.get("service_id")
        if policy_service_id and incident.service_id != policy_service_id:
            continue

        # priority check (optional)
        policy_priorities = match.get("priority", [])
        if isinstance(policy_priorities, str):
            policy_priorities = [policy_priorities]
        if policy_priorities and incident.priority.value not in policy_priorities:
            continue

        # All checks passed — this policy matches
        return policy

    return None


# ── Action item builder ───────────────────────────────────────────────────────
def _build_action_items(
    policy: dict,
    incident: Incident,
) -> list[ActionItem]:
    """
    Converts raw policy action dicts into typed ActionItem objects.
    Resolves 'service_id' target shorthand to actual service ID.
    """
    action_items = []

    for raw_action in policy.get("actions", []):
        action_str = raw_action.get("action", "")
        target = raw_action.get("target", incident.service_id)

        # Resolve 'service_id' shorthand
        if target == "service_id":
            target = incident.service_id

        try:
            action_type = ActionType(action_str)
        except ValueError:
            print(
                f"[policy_engine] ⚠️  Unknown action type: {action_str}",
                flush=True,
            )
            continue

        action_items.append(
            ActionItem(
                action=action_type,
                target=target,
                params=raw_action.get("params", {}),
            )
        )

    return action_items


# ── Reasoning builder (explainability) ───────────────────────────────────────
def _build_reasoning(
    incident: Incident,
    policy: dict,
    mode: ControllerMode,
    actions: list[ActionItem],
) -> str:
    """
    Builds a human-readable explanation of WHY this action was chosen.
    This is the explainability output stored in knowledge_store and paper.

    Format:
    [MODE] PolicyID matched IncidentType on service because SLO=STATE.
    Actions: ACTION1 on target1, ACTION2 on target2.
    Policy: <policy description>
    """
    action_strs = [f"{a.action.value} on {a.target}" for a in actions]
    actions_text = ", ".join(action_strs) if action_strs else "LOG_ONLY"

    slo_context = {
        SLOState.VIOLATED: "SLO is VIOLATED — immediate action required",
        SLOState.AT_RISK: "SLO is AT_RISK — preemptive action to prevent violation",
        SLOState.OK: "SLO is OK — conservative action or log only",
    }.get(incident.slo_state, "")

    mode_context = {
        ControllerMode.SLO_AWARE: "SLO-AWARE mode considers SLO state before acting",
        ControllerMode.METRIC_ONLY: "METRIC_ONLY mode acts on metric thresholds alone",
        ControllerMode.MANUAL: "MANUAL mode logs only",
    }.get(mode, "")

    return (
        f"[{mode.value.upper()}] Policy {policy['id']} matched "
        f"{incident.incident_type.value} on {incident.service_id}. "
        f"{slo_context}. "
        f"{mode_context}. "
        f"Actions: {actions_text}. "
        f"Rule: '{policy.get('description', '')}'"
    )


# ── Batch plan generation ─────────────────────────────────────────────────────
def generate_action_plans(
    incidents: list[Incident],
    mode: ControllerMode,
) -> list[ActionPlan]:
    """
    Generates action plans for a list of incidents.
    Filters out None results (no matching policy).
    Called by controller/main.py after incident detection.
    """
    plans = []
    for incident in incidents:
        plan = generate_action_plan(incident, mode)
        if plan:
            plans.append(plan)
    return plans


# ── LOG_ONLY check ────────────────────────────────────────────────────────────
def is_log_only_plan(plan: ActionPlan) -> bool:
    """
    Returns True if all actions in the plan are LOG_ONLY.
    actuator.py skips execution for LOG_ONLY plans.
    Used to count suppressed actions in results_analyzer.py (paper metric).
    """
    return all(a.action == ActionType.LOG_ONLY for a in plan.actions)


# ── Reload policies (for hot-reload support) ──────────────────────────────────
def reload_policies():
    """
    Reloads policies.yaml at runtime.
    Useful during experiments if you need to adjust policies without restart.
    """
    global _policies
    _policies = _load_policies()
    print(
        f"[policy_engine] Policies reloaded. " f"{len(_policies)} rules loaded.",
        flush=True,
    )
