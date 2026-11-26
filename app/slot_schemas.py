"""Pydantic schemas for the read-only reserved-slot trial API."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .slots import MAX_DEPLOYMENTS, MAX_NODES, MAX_SLOTS_PER_NODE

NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def validate_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("名称不能为空")
    if not NAME_PATTERN.fullmatch(value):
        raise ValueError(
            "名称只能包含 1-64 位字母、数字、'.'、'_'、'-'，且须以字母或数字开头"
        )
    return value


class NodeSpec(BaseModel):
    """One cluster node and the maximum empty slots that may be reserved."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(
        ...,
        validation_alias=AliasChoices("name", "node", "node_name", "nodeName"),
        description="节点名（本次试算最多 6 台）。",
    )
    max_reserved_slots: int = Field(
        default=MAX_SLOTS_PER_NODE,
        ge=0,
        le=MAX_SLOTS_PER_NODE,
        validation_alias=AliasChoices(
            "max_reserved_slots",
            "max_slots",
            "slot_cap",
            "capacity",
            "limit",
        ),
        description=(
            f"该节点最多愿意保留的空槽数，0-{MAX_SLOTS_PER_NODE}；"
            f"省略时按最大值 {MAX_SLOTS_PER_NODE} 处理。"
        ),
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return validate_name(value)


class PodPlacementSpec(BaseModel):
    """An existing Pod landing spot. A bare node-name string is also accepted."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("name", "pod", "pod_name", "podName"),
        description="Pod 名称，可省略；省略时按序号生成标识。",
    )
    node: str = Field(
        ...,
        validation_alias=AliasChoices("node", "node_name", "nodeName"),
        description="Pod 当前所在节点，必须出现在 nodes 列表中。",
    )

    @field_validator("node")
    @classmethod
    def _node(cls, value: str) -> str:
        return validate_name(value)

    @field_validator("name")
    @classmethod
    def _pod_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class DeploymentTrialSpec(BaseModel):
    """Existing placements and allowed replacement nodes for one Deployment."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(
        ...,
        validation_alias=AliasChoices("name", "deployment", "deployment_name"),
        description="Deployment 标识，必须已在本服务中提交过 replicas。",
    )
    pods: list[PodPlacementSpec] = Field(
        ...,
        max_length=MAX_NODES,
        validation_alias=AliasChoices(
            "pods",
            "placements",
            "pod_placements",
            "existing_pods",
            "current_pods",
        ),
        description=(
            "现有 Pod 落点；数量必须等于数据库快照中的目标 replicas，"
            "且同一 Deployment 的 Pod 必须位于不同节点。"
        ),
    )
    allowed_nodes: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "allowed_nodes",
            "candidate_nodes",
            "replaceable_nodes",
            "target_nodes",
        ),
        description=(
            "丢失副本允许补位的节点；必须来自 nodes。"
            "省略时允许全部已登记节点（仍受故障节点和同 Deployment 占点限制）。"
        ),
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return validate_name(value)

    @field_validator("pods", mode="before")
    @classmethod
    def _coerce_bare_node_strings(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [{"node": item} if isinstance(item, str) else item for item in value]


class SlotTrialRequest(BaseModel):
    """Request body for a minimum shared reserved-slot trial."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    nodes: list[NodeSpec] = Field(
        ...,
        min_length=1,
        max_length=MAX_NODES,
        validation_alias=AliasChoices("nodes", "cluster_nodes", "node_list"),
        description=f"参与试算的节点，最多 {MAX_NODES} 台。",
    )
    deployments: list[DeploymentTrialSpec] = Field(
        ...,
        min_length=1,
        max_length=MAX_DEPLOYMENTS,
        validation_alias=AliasChoices(
            "deployments", "workloads", "selected_deployments", "items"
        ),
        description=f"选中的 Deployment，最多 {MAX_DEPLOYMENTS} 个。",
    )
    preserve_spread: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "preserve_spread",
            "strict_spread",
            "enforce_distinct_nodes",
            "keep_pods_apart",
        ),
        description=(
            "为 true（默认）时，补位副本不能放到已承载同一 Deployment "
            "幸存 Pod 的节点，补齐后仍分居不同节点；为 false 时允许临时同节点堆叠。"
        ),
    )

    @model_validator(mode="after")
    def _validate_topology(self) -> "SlotTrialRequest":
        node_names = [node.name for node in self.nodes]
        if len(set(node_names)) != len(node_names):
            duplicates = sorted(
                {name for name in node_names if node_names.count(name) > 1}
            )
            raise ValueError(f"nodes 中存在重复节点名: {duplicates}")
        node_set = set(node_names)

        dep_names = [dep.name for dep in self.deployments]
        if len(set(dep_names)) != len(dep_names):
            duplicates = sorted(
                {name for name in dep_names if dep_names.count(name) > 1}
            )
            raise ValueError(f"deployments 中存在重复 Deployment 名: {duplicates}")

        for dep in self.deployments:
            pod_nodes = [pod.node for pod in dep.pods]

            unknown_nodes = sorted(set(pod_nodes) - node_set)
            if unknown_nodes:
                raise ValueError(
                    f"Deployment {dep.name!r} 的 Pod 落在未登记节点 "
                    f"{unknown_nodes}；请先在 nodes 中声明（最多 {MAX_NODES} 台）"
                )

            seen: set[str] = set()
            duplicated: set[str] = set()
            for node in pod_nodes:
                if node in seen:
                    duplicated.add(node)
                seen.add(node)
            if duplicated:
                raise ValueError(
                    f"Deployment {dep.name!r} 的多个 Pod 位于同一节点 "
                    f"{sorted(duplicated)}；同一 Deployment 的 Pod 须分居不同节点"
                )

            pod_names = [pod.name for pod in dep.pods if pod.name]
            if len(set(pod_names)) != len(pod_names):
                raise ValueError(
                    f"Deployment {dep.name!r} 提交了重复的 Pod 名称: {pod_names}"
                )

            if dep.allowed_nodes is None:
                dep.allowed_nodes = list(node_names)
            else:
                cleaned: list[str] = []
                for raw in dep.allowed_nodes:
                    name = validate_name(raw)
                    if name not in cleaned:
                        cleaned.append(name)
                unknown_allowed = sorted(set(cleaned) - node_set)
                if unknown_allowed:
                    raise ValueError(
                        f"Deployment {dep.name!r} 的 allowed_nodes 含未登记节点 "
                        f"{unknown_allowed}"
                    )
                dep.allowed_nodes = cleaned

        return self


#: Named Swagger /docs examples. They reference the idempotently seeded
#: ``slot-demo-*`` / ``slot-cap-*`` committed replica targets.
SLOT_TRIAL_EXAMPLES: dict[str, dict[str, Any]] = {
    "shared_slots_triangle": {
        "summary": "跨故障共用槽位：3 Deployment / 3 节点，最少 3 槽",
        "description": (
            "三个双副本 Deployment 呈三角形落点。最优方案每台节点留 1 槽、"
            "共 3 槽；每个节点的 1 个槽都被另外两种互斥故障场景共用。"
            "依赖启动时自动播种的 slot-demo-a/b/c。"
        ),
        "value": {
            "nodes": [
                {"name": "n1", "max_reserved_slots": 3},
                {"name": "n2", "max_reserved_slots": 3},
                {"name": "n3", "max_reserved_slots": 3},
            ],
            "deployments": [
                {
                    "name": "slot-demo-a",
                    "pods": [
                        {"name": "a-1", "node": "n1"},
                        {"name": "a-2", "node": "n2"},
                    ],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
                {
                    "name": "slot-demo-b",
                    "pods": [
                        {"name": "b-1", "node": "n2"},
                        {"name": "b-2", "node": "n3"},
                    ],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
                {
                    "name": "slot-demo-c",
                    "pods": [
                        {"name": "c-1", "node": "n1"},
                        {"name": "c-2", "node": "n3"},
                    ],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
            ],
        },
    },
    "unrecoverable_capacity": {
        "summary": "留满也补不齐：4 个丢失副本争抢 n2 的 3 个槽",
        "description": (
            "四个双副本 Deployment 在 n1 同时有 Pod，另一个 Pod 都在 n3，"
            "且只允许补到 n2。n1 或 n3 故障时都有 4 个副本要补，而 n2 最多"
            "留 3 槽，因此这两个故障场景无法恢复。依赖 slot-cap-1..4。"
        ),
        "value": {
            "nodes": [
                {"name": "n1", "max_reserved_slots": 3},
                {"name": "n2", "max_reserved_slots": 3},
                {"name": "n3", "max_reserved_slots": 3},
            ],
            "deployments": [
                {
                    "name": f"slot-cap-{i}",
                    "pods": [
                        {"name": f"c{i}-a", "node": "n1"},
                        {"name": f"c{i}-b", "node": "n3"},
                    ],
                    "allowed_nodes": ["n2"],
                }
                for i in range(1, 5)
            ],
        },
    },
    "single_shared_slot": {
        "summary": "最小共用：1 个 n3 槽被 n1/n2 两种故障共用",
        "description": "单 Deployment 双副本落在 n1、n2，只有限定的第三台节点 n3 可补位。",
        "value": {
            "nodes": [
                {"name": "n1", "max_reserved_slots": 3},
                {"name": "n2", "max_reserved_slots": 3},
                {"name": "n3", "max_reserved_slots": 3},
            ],
            "deployments": [
                {
                    "name": "slot-demo-a",
                    "pods": [
                        {"name": "a-1", "node": "n1"},
                        {"name": "a-2", "node": "n2"},
                    ],
                    "allowed_nodes": ["n3"],
                }
            ],
        },
    },
}


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class SnapshotInfo(BaseModel):
    source: str = Field(description="固定为 committed_sqlite_snapshot。")
    consistent_transaction: bool = Field(
        description="所有目标副本数是否在同一个已提交读事务/快照中读取。"
    )
    read_at: str
    deployment_versions: dict[str, int] = Field(
        description="快照中各 Deployment 的单调版本号。"
    )


class NodeReservationOut(BaseModel):
    node: str
    reserved_slots: int = Field(description="建议预留（或方案实际给出）的空槽数。")
    max_reserved_slots: int = Field(description="请求中该节点的留槽上限。")


class LostPodOut(BaseModel):
    deployment: str
    pod: str
    from_node: str


class ReplacementOut(BaseModel):
    deployment: str
    pod: str
    failed_node: str
    from_node: str
    target_node: str


class UnplacedPodOut(BaseModel):
    deployment: str
    pod: str
    from_node: str
    eligible_nodes: list[str]
    reason_code: str
    reason: str


class ScenarioOut(BaseModel):
    failed_node: str
    recoverable: bool
    basis: Literal["minimum_plan", "max_capacity"] = Field(
        description=(
            "补位安排依据的容量方案：可恢复场景使用总槽数最少方案；"
            "不可恢复场景在各节点留满上限下做诊断性试排。"
        )
    )
    lost_pod_count: int
    lost_pods: list[LostPodOut]
    replacements: list[ReplacementOut]
    slots_used: dict[str, int] = Field(
        description="本次故障安排在各节点实际占用的补位槽数（含 0 值节点）。"
    )
    unplaced_pods: list[UnplacedPodOut] = Field(default_factory=list)
    reason_code: str | None = None
    message: str | None = None


class SlotSharingOut(BaseModel):
    node: str
    reserved_slots: int
    peak_slots_used: int
    shared_by_scenario_count: int
    used_by_failure_scenarios: list[str] = Field(
        description="该节点的预留槽在哪些（互斥的）单节点故障场景中被使用。"
    )


class SlotTrialResponse(BaseModel):
    accepted: Literal[True] = True
    feasible: bool = Field(
        description="是否所有单节点故障场景都能在留槽上限内补齐副本。"
    )
    all_node_failures_recoverable: bool
    preserve_spread: bool = Field(
        description="本次试算是否要求补位后同一 Deployment 仍分居不同节点。"
    )
    total_reserved_slots: int = Field(
        description=(
            "可全部恢复时为覆盖所有故障的最少总槽数；存在不可恢复场景时，"
            "此值为覆盖其余可恢复场景的最少总槽数。"
        )
    )
    reservation_plan: list[NodeReservationOut]
    max_capacity_plan: list[NodeReservationOut] = Field(
        description="每台节点都留到请求上限的方案，用于不可恢复场景诊断。"
    )
    slot_sharing: list[SlotSharingOut]
    shared_slot_nodes: list[str] = Field(
        description="同一预留槽被至少两个故障场景共用的节点。"
    )
    nodes_evaluated: int
    deployments_evaluated: int
    target_replicas: dict[str, int]
    snapshot: SnapshotInfo
    scenarios: list[ScenarioOut]
    recoverable_nodes: list[str]
    unrecoverable_nodes: list[str]
    message: str
