"""Single-node-failure reserved-slot trial calculation.

This module is intentionally pure (no FastAPI, no SQLite) so the planning
rules can be unit tested directly.

Problem summary
---------------
* At most :data:`MAX_NODES` nodes, each reservable cap ``0..MAX_SLOTS_PER_NODE``.
* At most :data:`MAX_DEPLOYMENTS` Deployments; every Deployment's existing
  Pods sit on pairwise distinct nodes.
* Exactly one node fails per scenario. Pods on that node are lost; surviving
  Pods stay in place. A lost replica may only be restarted on an allowed
  surviving node that does not already host a Pod of the same Deployment
  (the distinct-node spread invariant is preserved by the replacement).
* Every replacement consumes one reserved slot on its target node.
* Failure scenarios are alternatives, therefore the same reserved slot may
  cover different failures: the reservation at node ``j`` only has to equal
  the *maximum* usage on ``j`` across scenarios, never the sum.

The optimum is found exhaustively over all reservation vectors
``0 <= r[j] <= cap[j]``. With at most six nodes and three slots per node
there are at most ``4**6 == 4096`` vectors. Feasibility of one failure
scenario is a tiny capacitated bipartite matching (lost Pods -> free slots),
solved exactly with an augmenting-path matcher.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

MAX_DEPLOYMENTS = 8
MAX_NODES = 6
MAX_SLOTS_PER_NODE = 3


@dataclass(frozen=True)
class PodTopology:
    """One existing Pod placement."""

    pod: str
    node: int


@dataclass(frozen=True)
class DeploymentTopology:
    """Normalized trial input for one Deployment.

    ``pod_nodes`` are pairwise distinct; ``allowed_nodes`` is the set of
    node indices where a replacement replica may be started.
    """

    name: str
    target_replicas: int
    pods: tuple[PodTopology, ...]
    allowed_nodes: frozenset[int]


@dataclass(frozen=True)
class LostPod:
    deployment_index: int
    pod_index: int
    node: int


@dataclass
class ScenarioResult:
    """Planning result for the failure of one node."""

    failed_node: int
    complete: bool
    basis: str  # "minimum_plan" | "max_capacity"
    capacities: tuple[int, ...]
    lost: tuple[LostPod, ...]
    # target node index per lost Pod, aligned with ``lost``; None if unplaced
    assignment: tuple[int | None, ...]
    loads: tuple[int, ...]
    # For each lost Pod that could not be placed at full capacity, the
    # eligibility explanation. Empty when the scenario is complete.
    unplaced_reasons: tuple[dict[str, object], ...] = ()
    reason_code: str | None = None


def eligible_nodes(
    deployment: DeploymentTopology,
    failed_node: int,
    node_count: int,
    preserve_spread: bool = True,
) -> list[int]:
    """Return legal replacement targets for a lost Pod.

    Rules: the failed node is gone; the node must be in the Deployment's
    allowed set; and, when ``preserve_spread`` is set, it must not already
    host a surviving Pod of the same Deployment, so the pairwise-distinct
    placement invariant survives the replacement. With
    ``preserve_spread=False`` temporary co-location is accepted.
    """

    occupied = {pod.node for pod in deployment.pods}
    return [
        node
        for node in range(node_count)
        if node != failed_node
        and node in deployment.allowed_nodes
        and (not preserve_spread or node not in occupied)
    ]


def _match_scenario(
    deployments: Sequence[DeploymentTopology],
    failed_node: int,
    capacities: Sequence[int],
    preserve_spread: bool = True,
) -> tuple[tuple[LostPod, ...], tuple[int | None, ...], tuple[int, ...]]:
    """Solve one scenario as maximum bipartite matching.

    Each reservable slot is an independent right-side vertex; node capacity
    is therefore represented by repeating the node for each available slot.
    Returns the lost Pods, their assigned node index (or ``None``), and the
    per-node used-slot counts.
    """

    node_count = len(capacities)
    effective = [
        0 if node == failed_node else int(capacities[node])
        for node in range(node_count)
    ]

    lost: list[LostPod] = []
    for dep_index, deployment in enumerate(deployments):
        for pod_index, pod in enumerate(deployment.pods):
            if pod.node == failed_node:
                lost.append(LostPod(dep_index, pod_index, pod.node))

    # Deterministic slot ordering: node order, then slot copy order.
    slot_nodes: list[int] = []
    for node, capacity in enumerate(effective):
        slot_nodes.extend([node] * max(0, capacity))

    eligible_slot_ids: list[list[int]] = []
    for item in lost:
        candidates = set(
            eligible_nodes(
                deployments[item.deployment_index],
                failed_node,
                node_count,
                preserve_spread,
            )
        )
        eligible_slot_ids.append(
            [sid for sid, node in enumerate(slot_nodes) if node in candidates]
        )

    # Kuhn augmenting-path matching. match_slot[sid] = lost-item index.
    match_slot: dict[int, int] = {}

    def augment(item: int, seen: set[int]) -> bool:
        for slot_id in eligible_slot_ids[item]:
            if slot_id in seen:
                continue
            seen.add(slot_id)
            owner = match_slot.get(slot_id)
            if owner is None or augment(owner, seen):
                match_slot[slot_id] = item
                return True
        return False

    for item in range(len(lost)):
        augment(item, set())

    assignment: list[int | None] = [None] * len(lost)
    loads = [0] * node_count
    for slot_id, item in match_slot.items():
        target = slot_nodes[slot_id]
        assignment[item] = target
        loads[target] += 1

    return tuple(lost), tuple(assignment), tuple(loads)


def solve_scenario(
    deployments: Sequence[DeploymentTopology],
    failed_node: int,
    capacities: Sequence[int],
    *,
    basis: str,
    explain: bool = False,
    preserve_spread: bool = True,
) -> ScenarioResult:
    """Plan one failure scenario under the given reservation vector."""

    lost, assignment, loads = _match_scenario(
        deployments, failed_node, capacities, preserve_spread
    )
    complete = all(target is not None for target in assignment)

    unplaced_reasons: list[dict[str, object]] = []
    reason_code: str | None = None
    if not complete and explain:
        structural = False
        for item, target in zip(lost, assignment):
            if target is not None:
                continue
            deployment = deployments[item.deployment_index]
            candidates = eligible_nodes(
                deployment,
                failed_node,
                len(capacities),
                preserve_spread,
            )
            if not candidates:
                structural = True
                code = "no_eligible_surviving_node"
                reason = (
                    "允许补位的节点中没有幸存且未承载本 Deployment Pod "
                    "的节点（可能只允许故障节点，或允许的节点已被同 "
                    "Deployment 的幸存 Pod 占用）。"
                )
            else:
                code = "insufficient_slot_capacity"
                reason = (
                    "存在可补位节点，但其预留槽已被其他丢失副本占满；"
                    "即使各节点留满空槽，总补位能力仍不足。"
                )
            unplaced_reasons.append(
                {
                    "deployment_index": item.deployment_index,
                    "pod_index": item.pod_index,
                    "node": item.node,
                    "eligible_nodes": tuple(candidates),
                    "reason_code": code,
                    "reason": reason,
                }
            )
        reason_code = (
            "no_eligible_surviving_node"
            if structural
            else "insufficient_slot_capacity"
        )

    return ScenarioResult(
        failed_node=failed_node,
        complete=complete,
        basis=basis,
        capacities=tuple(int(value) for value in capacities),
        lost=lost,
        assignment=assignment,
        loads=tuple(loads),
        unplaced_reasons=tuple(unplaced_reasons),
        reason_code=reason_code,
    )


def _reservation_vectors(caps: Sequence[int]) -> list[tuple[int, ...]]:
    """All reservation vectors, smallest total first, lex tie-break."""

    ranges = [range(int(cap) + 1) for cap in caps]

    def generate(index: int, current: list[int]) -> list[tuple[int, ...]]:
        if index == len(caps):
            return [tuple(current)]
        vectors: list[tuple[int, ...]] = []
        for value in ranges[index]:
            current.append(value)
            vectors.extend(generate(index + 1, current))
            current.pop()
        return vectors

    vectors = generate(0, [])
    vectors.sort(key=lambda vector: (sum(vector), vector))
    return vectors


@dataclass
class TrialResult:
    """Complete optimization output before name-based serialization."""

    caps: tuple[int, ...]
    optimal_reservation: tuple[int, ...]
    optimal_total: int
    all_recoverable: bool
    recoverable_nodes: tuple[int, ...]
    unrecoverable_nodes: tuple[int, ...]
    # One result per failed node. Recoverable scenarios use the optimal
    # reservation; unrecoverable ones carry full-capacity diagnostics.
    scenarios: tuple[ScenarioResult, ...]
    # Reservation vector the scenario results are planned against:
    # optimal_reservation when all recoverable, otherwise the same optimum
    # over just the recoverable subset.
    plan_covers: tuple[int, ...]


def plan_trial(
    caps: Sequence[int],
    deployments: Sequence[DeploymentTopology],
    preserve_spread: bool = True,
) -> TrialResult:
    """Find the minimum-total shared reservation plan.

    First every node failure is tested against the submitted per-node cap
    (i.e. "leave every node full"). Scenarios that fail there can never be
    recovered by reservation alone. Then all reservation vectors are tried
    from smallest total upwards; the first that handles every recoverable
    scenario is the exact global optimum because feasibility is checked by
    an exact matcher and vectors are enumerated in total-slot order.
    """

    node_count = len(caps)
    caps_tuple = tuple(int(value) for value in caps)

    max_results: dict[int, ScenarioResult] = {}
    recoverable: list[int] = []
    unrecoverable: list[int] = []
    for failed_node in range(node_count):
        result = solve_scenario(
            deployments,
            failed_node,
            caps_tuple,
            basis="max_capacity",
            explain=True,
            preserve_spread=preserve_spread,
        )
        max_results[failed_node] = result
        if result.complete:
            recoverable.append(failed_node)
        else:
            unrecoverable.append(failed_node)

    best_vector: tuple[int, ...] | None = None
    best_results: dict[int, ScenarioResult] = {}

    for vector in _reservation_vectors(caps_tuple):
        candidate_results: dict[int, ScenarioResult] = {}
        for failed_node in recoverable:
            result = solve_scenario(
                deployments,
                failed_node,
                vector,
                basis="minimum_plan",
                preserve_spread=preserve_spread,
            )
            if not result.complete:
                break
            candidate_results[failed_node] = result
        else:
            best_vector = vector
            best_results = candidate_results
            break

    # caps itself always handles every "recoverable at cap" scenario, so the
    # enumeration must find a vector. This guard protects future refactors.
    if best_vector is None:  # pragma: no cover - defensive
        best_vector = caps_tuple
        best_results = {
            node: max_results[node] for node in recoverable
        }

    scenarios: list[ScenarioResult] = []
    for failed_node in range(node_count):
        if failed_node in best_results:
            scenarios.append(best_results[failed_node])
        else:
            scenarios.append(max_results[failed_node])

    return TrialResult(
        caps=caps_tuple,
        optimal_reservation=best_vector,
        optimal_total=sum(best_vector),
        all_recoverable=not unrecoverable,
        recoverable_nodes=tuple(recoverable),
        unrecoverable_nodes=tuple(unrecoverable),
        scenarios=tuple(scenarios),
        plan_covers=best_vector,
    )
