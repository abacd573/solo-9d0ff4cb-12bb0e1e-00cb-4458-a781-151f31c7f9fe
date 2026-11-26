"""Read committed replica targets and run the reserved-slot trial."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .slot_schemas import SlotTrialRequest
from .slots import DeploymentTopology, PodTopology, plan_trial


class SnapshotTargetsError(Exception):
    """Request cannot be matched to valid committed replica targets."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(payload.get("message", "snapshot target error"))
        self.payload = payload


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_replica_snapshot(
    conn: sqlite3.Connection,
    deployment_names: list[str],
) -> dict[str, dict[str, Any]]:
    """Read target replicas for all selected Deployments from ONE snapshot.

    A single explicit transaction establishes the SQLite read snapshot; all
    selected rows are then read consistently and only see data committed
    before the read. The transaction is rolled back because the trial is
    strictly read-only.
    """

    placeholders = ",".join("?" for _ in deployment_names)
    query = f"""
        SELECT d.deployment   AS deployment,
               d.version      AS version,
               c.value_json   AS replicas_json
        FROM deployment_state d
        LEFT JOIN config_field c
          ON c.deployment = d.deployment
         AND c.field_key = 'replicas'
        WHERE d.deployment IN ({placeholders})
    """

    conn.execute("BEGIN")
    try:
        rows = conn.execute(query, deployment_names).fetchall()
        conn.execute("ROLLBACK")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    snapshot: dict[str, dict[str, Any]] = {}
    for row in rows:
        replicas: int | None = None
        raw = row["replicas_json"]
        if raw is not None:
            try:
                value = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                value = None
            # bool is a subclass of int but is not a valid replica count.
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                replicas = value
        snapshot[row["deployment"]] = {
            "version": int(row["version"]),
            "replicas": replicas,
        }
    return snapshot


def _pod_label(dep_name: str, index: int, supplied_name: str | None) -> str:
    if supplied_name:
        return supplied_name
    return f"{dep_name}-pod-{index + 1}"


def run_trial(
    conn: sqlite3.Connection,
    request: SlotTrialRequest,
) -> dict[str, Any]:
    """Validate against the committed snapshot and build the response dict."""

    node_names = [node.name for node in request.nodes]
    node_index = {name: i for i, name in enumerate(node_names)}
    caps = [node.max_reserved_slots for node in request.nodes]

    deployment_names = [dep.name for dep in request.deployments]
    snapshot = read_replica_snapshot(conn, deployment_names)

    missing: list[str] = []
    without_replicas: list[str] = []
    invalid_replicas: list[str] = []
    targets: dict[str, int] = {}
    versions: dict[str, int] = {}

    for name in deployment_names:
        entry = snapshot.get(name)
        if entry is None:
            missing.append(name)
            continue
        versions[name] = entry["version"]
        replicas = entry["replicas"]
        if replicas is None:
            # Distinguish "field never committed" from corrupt JSON: the
            # snapshot query cannot tell them apart here, but both mean the
            # committed replicas target is unavailable for trial.
            without_replicas.append(name)
            continue
        if replicas < 0:  # pragma: no cover - guarded by reader
            invalid_replicas.append(name)
            continue
        targets[name] = replicas

    if missing or without_replicas or invalid_replicas:
        problems: list[dict[str, Any]] = []
        if missing:
            problems.append(
                {
                    "code": "deployment_not_found",
                    "deployments": missing,
                    "message": "数据库快照中没有这些 Deployment 的已提交状态。",
                }
            )
        if without_replicas:
            problems.append(
                {
                    "code": "replicas_not_committed",
                    "deployments": without_replicas,
                    "message": "这些 Deployment 尚未提交 replicas 目标副本数。",
                }
            )
        if invalid_replicas:
            problems.append(
                {
                    "code": "invalid_committed_replicas",
                    "deployments": invalid_replicas,
                    "message": "快照中的 replicas 不是合法的非负整数。",
                }
            )
        raise SnapshotTargetsError(
            {
                "accepted": False,
                "code": "snapshot_targets_unavailable",
                "message": (
                    "目标副本数必须来自同一个已提交数据库快照；请先通过 "
                    "POST /claims 提交 replicas 后再试算。"
                ),
                "errors": problems,
                "hint": {
                    "method": "POST",
                    "path": "/claims",
                    "example": {
                        "manager": "slot-trial-seed",
                        "deployment": deployment_names[0],
                        "replicas": 2,
                    },
                },
            }
        )

    # Pod count must equal the snapshot target for every selected Deployment.
    count_errors: list[dict[str, Any]] = []
    for dep in request.deployments:
        target = targets[dep.name]
        submitted = len(dep.pods)
        if submitted != target:
            count_errors.append(
                {
                    "deployment": dep.name,
                    "code": "pod_count_mismatch",
                    "target_replicas": target,
                    "submitted_pods": submitted,
                    "message": (
                        f"现有 Pod 数 {submitted} 不等于快照目标副本数 {target}"
                    ),
                }
            )
    if count_errors:
        raise SnapshotTargetsError(
            {
                "accepted": False,
                "code": "pod_count_mismatch",
                "message": "每个 Deployment 的现有 Pod 数必须等于目标副本数。",
                "errors": count_errors,
                "target_replicas": targets,
            }
        )

    # Build normalized topology.
    topologies: list[DeploymentTopology] = []
    pod_labels: dict[str, list[str]] = {}
    for dep in request.deployments:
        labels = [
            _pod_label(dep.name, i, pod.name) for i, pod in enumerate(dep.pods)
        ]
        # Guarantee unique output labels even if a supplied name collides
        # with a generated one (duplicate supplied names are rejected earlier).
        used_labels: set[str] = set()
        for i, label in enumerate(labels):
            if label in used_labels:
                suffix = 2
                while f"{label}~{suffix}" in used_labels:
                    suffix += 1
                label = f"{label}~{suffix}"
                labels[i] = label
            used_labels.add(label)
        pod_labels[dep.name] = labels
        pods = tuple(
            PodTopology(pod=labels[i], node=node_index[pod.node])
            for i, pod in enumerate(dep.pods)
        )
        allowed = frozenset(
            node_index[name]
            for name in (dep.allowed_nodes or node_names)
            if name in node_index
        )
        topologies.append(
            DeploymentTopology(
                name=dep.name,
                target_replicas=targets[dep.name],
                pods=pods,
                allowed_nodes=allowed,
            )
        )

    result = plan_trial(caps, topologies, request.preserve_spread)

    # ---- Serialize -------------------------------------------------------
    def lost_pod_out(dep_i: int, pod_i: int, node_i: int) -> dict[str, str]:
        dep_name = deployment_names[dep_i]
        return {
            "deployment": dep_name,
            "pod": pod_labels[dep_name][pod_i],
            "from_node": node_names[node_i],
        }

    scenarios_out: list[dict[str, Any]] = []
    for scenario in result.scenarios:
        failed_name = node_names[scenario.failed_node]
        lost_out = [
            lost_pod_out(item.deployment_index, item.pod_index, item.node)
            for item in scenario.lost
        ]

        replacements_out: list[dict[str, str]] = []
        for item, target_node in zip(scenario.lost, scenario.assignment):
            if target_node is None:
                continue
            dep_name = deployment_names[item.deployment_index]
            replacements_out.append(
                {
                    "deployment": dep_name,
                    "pod": pod_labels[dep_name][item.pod_index],
                    "failed_node": failed_name,
                    "from_node": node_names[item.node],
                    "target_node": node_names[target_node],
                }
            )

        slots_used = {
            node_names[i]: int(scenario.loads[i])
            for i in range(len(node_names))
        }

        unplaced_out: list[dict[str, Any]] = []
        for reason in scenario.unplaced_reasons:
            dep_i = int(reason["deployment_index"])
            pod_i = int(reason["pod_index"])
            node_i = int(reason["node"])
            eligible_indices = reason["eligible_nodes"]
            unplaced_out.append(
                {
                    "deployment": deployment_names[dep_i],
                    "pod": pod_labels[deployment_names[dep_i]][pod_i],
                    "from_node": node_names[node_i],
                    "eligible_nodes": [node_names[i] for i in eligible_indices],
                    "reason_code": reason["reason_code"],
                    "reason": reason["reason"],
                }
            )

        if scenario.complete:
            used_summary = ", ".join(
                f"{node_names[i]}+{scenario.loads[i]}"
                for i in range(len(node_names))
                if scenario.loads[i] > 0
            ) or "无需补位"
            message = (
                f"{failed_name} 故障时丢失 {len(scenario.lost)} 个副本，"
                f"已全部补回；实际用槽：{used_summary}。"
            )
        else:
            message = (
                f"{failed_name} 故障时，即使每台节点都留满空槽，仍有 "
                f"{len(unplaced_out)} 个副本无法补齐"
                f"（诊断依据：{scenario.basis}）。"
            )

        scenarios_out.append(
            {
                "failed_node": failed_name,
                "recoverable": scenario.complete,
                "basis": scenario.basis,
                "lost_pod_count": len(scenario.lost),
                "lost_pods": lost_out,
                "replacements": replacements_out,
                "slots_used": slots_used,
                "unplaced_pods": unplaced_out,
                "reason_code": scenario.reason_code,
                "message": message,
            }
        )

    reservation_plan = [
        {
            "node": node_names[i],
            "reserved_slots": int(result.optimal_reservation[i]),
            "max_reserved_slots": int(result.caps[i]),
        }
        for i in range(len(node_names))
    ]
    max_capacity_plan = [
        {
            "node": node_names[i],
            "reserved_slots": int(result.caps[i]),
            "max_reserved_slots": int(result.caps[i]),
        }
        for i in range(len(node_names))
    ]

    # Cross-failure sharing report, based on the minimum-plan scenarios.
    sharing_out: list[dict[str, Any]] = []
    shared_nodes: list[str] = []
    min_scenarios = {
        scenario.failed_node: scenario
        for scenario in result.scenarios
        if scenario.basis == "minimum_plan"
    }
    for i in range(len(node_names)):
        used_by = [
            node_names[failed_i]
            for failed_i in result.recoverable_nodes
            if min_scenarios[failed_i].loads[i] > 0
        ]
        peak = max(
            (min_scenarios[failed_i].loads[i] for failed_i in result.recoverable_nodes),
            default=0,
        )
        entry = {
            "node": node_names[i],
            "reserved_slots": int(result.optimal_reservation[i]),
            "peak_slots_used": int(peak),
            "shared_by_scenario_count": len(used_by),
            "used_by_failure_scenarios": used_by,
        }
        sharing_out.append(entry)
        if len(used_by) >= 2:
            shared_nodes.append(node_names[i])

    recoverable_names = [node_names[i] for i in result.recoverable_nodes]
    unrecoverable_names = [node_names[i] for i in result.unrecoverable_nodes]

    if result.all_recoverable:
        if shared_nodes:
            sharing_clause = (
                "；节点 "
                + "、".join(shared_nodes)
                + " 的预留槽被多个互斥故障场景共用（槽位按场景取峰值，不按故障数相加）"
            )
        else:
            sharing_clause = ""
        message = (
            f"任意单节点故障均可补齐：{len(node_names)} 台节点共预留 "
            f"{result.optimal_total} 个空槽即为总槽数最少方案{sharing_clause}。"
        )
    else:
        message = (
            f"节点 {'、'.join(unrecoverable_names)} 故障时，即使各节点留满"
            f"（共 {sum(result.caps)} 槽）也无法补齐；其余故障场景的最少"
            f"共用预留方案为 {result.optimal_total} 槽。"
        )

    return {
        "accepted": True,
        "feasible": result.all_recoverable,
        "all_node_failures_recoverable": result.all_recoverable,
        "preserve_spread": request.preserve_spread,
        "total_reserved_slots": result.optimal_total,
        "reservation_plan": reservation_plan,
        "max_capacity_plan": max_capacity_plan,
        "slot_sharing": sharing_out,
        "shared_slot_nodes": shared_nodes,
        "nodes_evaluated": len(node_names),
        "deployments_evaluated": len(deployment_names),
        "target_replicas": targets,
        "snapshot": {
            "source": "committed_sqlite_snapshot",
            "consistent_transaction": True,
            "read_at": _utc_now(),
            "deployment_versions": versions,
        },
        "scenarios": scenarios_out,
        "recoverable_nodes": recoverable_names,
        "unrecoverable_nodes": unrecoverable_names,
        "message": message,
    }
