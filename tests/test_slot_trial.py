"""Tests for the reserved-slot trial planner and HTTP API.

The pure planner is cross-checked on randomized small topologies against an
independent brute-force assignment enumerator. The HTTP tests use a real
FastAPI TestClient plus a temporary SQLite database and exercise the
committed-snapshot contract.
"""

from __future__ import annotations

import itertools
import os
import random
import unittest

# Isolate the API tests in a temporary DB before importing the application.
_TEST_DB = "/tmp/slot_trial_unittest.db"
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(_TEST_DB + suffix)
    except FileNotFoundError:
        pass
os.environ["DB_PATH"] = _TEST_DB
os.environ["SLOT_TRIAL_SEED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.slots import (  # noqa: E402
    DeploymentTopology,
    PodTopology,
    eligible_nodes,
    plan_trial,
)

API_PATH = "/api/v1/reservation-trials"


def make_dep(name, nodes, allowed=None, node_count=None):
    n = node_count if node_count is not None else max(nodes + [-1]) + 1
    if allowed is None:
        allowed = frozenset(range(n))
    else:
        allowed = frozenset(allowed)
    return DeploymentTopology(
        name=name,
        target_replicas=len(nodes),
        pods=tuple(PodTopology(f"{name}-{i}", node) for i, node in enumerate(nodes)),
        allowed_nodes=allowed,
    )


# ---------------------------------------------------------------------------
# Pure planner tests
# ---------------------------------------------------------------------------


class SlotPlannerTest(unittest.TestCase):
    def test_single_slot_shared_by_two_failures(self):
        # 2 replicas on n1/n2, only spare spread target is n3.
        deps = [make_dep("d", [0, 1], node_count=3)]
        result = plan_trial((3, 3, 3), deps)

        self.assertTrue(result.all_recoverable)
        self.assertEqual(result.optimal_reservation, (0, 0, 1))
        self.assertEqual(result.optimal_total, 1)

        by_failed = {s.failed_node: s for s in result.scenarios}
        # Both n1 and n2 failures use the SAME n3 slot.
        self.assertEqual(by_failed[0].loads, (0, 0, 1))
        self.assertEqual(by_failed[1].loads, (0, 0, 1))
        self.assertEqual(by_failed[2].loads, (0, 0, 0))

    def test_triangle_minimum_three_each_shared_twice(self):
        deps = [
            make_dep("a", [0, 1], node_count=3),
            make_dep("b", [1, 2], node_count=3),
            make_dep("c", [0, 2], node_count=3),
        ]
        result = plan_trial((3, 3, 3), deps)

        self.assertTrue(result.all_recoverable)
        self.assertEqual(result.optimal_total, 3)
        self.assertEqual(result.optimal_reservation, (1, 1, 1))

        # Every replacement must land on an allowed surviving node that does
        # not already host the same Deployment.
        for scenario in result.scenarios:
            self.assertTrue(scenario.complete)
            for item, target in zip(scenario.lost, scenario.assignment):
                self.assertIsNotNone(target)
                dep = deps[item.deployment_index]
                self.assertNotEqual(target, scenario.failed_node)
                self.assertIn(target, dep.allowed_nodes)
                self.assertNotIn(target, {p.node for p in dep.pods})
            for node, used in enumerate(scenario.loads):
                self.assertLessEqual(used, result.optimal_reservation[node])

    def test_failed_node_own_reserved_slots_are_unusable(self):
        # Only allowed replacement for the n1 Pod is n1 itself -> when n1
        # fails its own reserved slots must not help.
        deps = [make_dep("d", [0], allowed=[0, 1], node_count=2)]
        # Restrict allowed to n1(index 0) only for the lost-on-0 case.
        deps = [make_dep("d", [0], allowed=[0], node_count=2)]
        result_full = plan_trial((3, 3), deps)
        self.assertFalse(result_full.all_recoverable)
        self.assertEqual(result_full.unrecoverable_nodes, (0,))
        scenario = result_full.scenarios[0]
        self.assertEqual(scenario.reason_code, "no_eligible_surviving_node")

    def test_capacity_shortfall_at_max_is_unrecoverable(self):
        # Four Deployments lose their n1 Pod together; all replacements may
        # only go to n2 whose cap is 3 -> one replica short.
        deps = [make_dep(f"c{i}", [0, 2], allowed=[1]) for i in range(4)]
        result = plan_trial((3, 3, 3), deps)

        self.assertFalse(result.all_recoverable)
        self.assertEqual(set(result.unrecoverable_nodes), {0, 2})
        self.assertEqual(result.recoverable_nodes, (1,))
        for node in result.unrecoverable_nodes:
            scenario = result.scenarios[node]
            self.assertFalse(scenario.complete)
            self.assertEqual(scenario.reason_code, "insufficient_slot_capacity")
            self.assertEqual(sum(scenario.loads), 3)
            self.assertEqual(len(scenario.unplaced_reasons), 1)

    def test_zero_caps_make_any_loss_unrecoverable(self):
        deps = [make_dep("d", [0, 1], node_count=2)]
        result = plan_trial((0, 0), deps)
        self.assertFalse(result.all_recoverable)
        self.assertEqual(set(result.unrecoverable_nodes), {0, 1})

    def test_spread_toggle_changes_two_node_outcome(self):
        # 2 replicas on the only 2 nodes, both nodes allowed.
        deps = [make_dep("d", [0, 1], allowed=[0, 1], node_count=2)]

        strict = plan_trial((3, 3), deps, preserve_spread=True)
        self.assertFalse(strict.all_recoverable)
        self.assertEqual(set(strict.unrecoverable_nodes), {0, 1})

        stacked = plan_trial((3, 3), deps, preserve_spread=False)
        self.assertTrue(stacked.all_recoverable)
        self.assertEqual(stacked.optimal_reservation, (1, 1))
        self.assertEqual(stacked.optimal_total, 2)

    def test_eight_deployments_six_nodes_bounds(self):
        # Maximum shape: 6 nodes, 8 deployments each with one pod on node 0
        # and allowed everywhere else. Failure node 0 loses 8 but total cap
        # is at most 15 on survivors (5*3) -> recoverable.
        deps = [make_dep(f"d{i}", [0], allowed=range(6), node_count=6) for i in range(8)]
        result = plan_trial((3,) * 6, deps)
        self.assertTrue(result.all_recoverable)
        self.assertLessEqual(result.optimal_total, 15)


# ---------------------------------------------------------------------------
# Independent brute-force cross-check
# ---------------------------------------------------------------------------


def brute_scenario_feasible(deps, failed, caps, vector):
    lost = []
    for di, dep in enumerate(deps):
        for pod in dep.pods:
            if pod.node == failed:
                lost.append(di)
    candidates = [eligible_nodes(deps[di], failed, len(caps)) for di in lost]
    if any(not c for c in candidates):
        return False
    for choices in itertools.product(*candidates):
        loads = [0] * len(caps)
        for node in choices:
            loads[node] += 1
        if all(
            loads[j] <= (0 if j == failed else vector[j])
            for j in range(len(caps))
        ):
            return True
    return False


def brute_plan(caps, deps):
    m = len(caps)
    recoverable = []
    for f in range(m):
        if brute_scenario_feasible(deps, f, caps, caps):
            recoverable.append(f)

    best = None
    vectors = list(itertools.product(*[range(c + 1) for c in caps]))
    vectors.sort(key=lambda v: (sum(v), v))
    for vector in vectors:
        if all(
            brute_scenario_feasible(deps, f, caps, vector) for f in recoverable
        ):
            best = vector
            break
    return tuple(recoverable), best


class BruteForceOptimalityTest(unittest.TestCase):
    def test_random_small_topologies_match_brute_force(self):
        rng = random.Random(20261126)
        for trial in range(120):
            m = rng.randint(1, 4)
            caps = tuple(rng.randint(0, 2) for _ in range(m))
            dep_count = rng.randint(1, 4)
            deps = []
            for di in range(dep_count):
                target = rng.randint(0, min(3, m))
                nodes = rng.sample(range(m), target)
                allowed = frozenset(
                    rng.sample(range(m), rng.randint(0, m))
                )
                deps.append(
                    DeploymentTopology(
                        name=f"d{di}",
                        target_replicas=target,
                        pods=tuple(
                            PodTopology(f"p{pi}", node)
                            for pi, node in enumerate(nodes)
                        ),
                        allowed_nodes=allowed,
                    )
                )

            result = plan_trial(caps, deps)
            bf_recoverable, bf_best = brute_plan(caps, deps)

            self.assertEqual(
                result.recoverable_nodes,
                bf_recoverable,
                msg=f"recoverable mismatch trial={trial} caps={caps}",
            )
            self.assertIsNotNone(bf_best)
            self.assertEqual(
                result.optimal_total,
                sum(bf_best),
                msg=f"optimum mismatch trial={trial} caps={caps} deps={deps}",
            )
            # The returned vector itself must pass the independent checker.
            for failed in result.recoverable_nodes:
                self.assertTrue(
                    brute_scenario_feasible(
                        deps, failed, caps, result.optimal_reservation
                    )
                )


# ---------------------------------------------------------------------------
# HTTP API tests (real app + temporary committed SQLite snapshot)
# ---------------------------------------------------------------------------


class SlotTrialHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_cm = TestClient(app)
        cls.client = cls.client_cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_cm.__exit__(None, None, None)

    def commit_replicas(self, name, replicas):
        response = self.client.post(
            "/claims",
            json={
                "manager": "unit-test",
                "deployment": name,
                "replicas": replicas,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_docs_and_openapi_present(self):
        self.assertEqual(self.client.get("/docs").status_code, 200)
        spec = self.client.get("/openapi.json").json()
        self.assertIn(API_PATH, spec["paths"])

    def test_shared_slots_end_to_end(self):
        for name in ("http-a", "http-b", "http-c"):
            self.commit_replicas(name, 2)

        body = {
            "nodes": [{"name": f"n{i}", "max_reserved_slots": 3} for i in (1, 2, 3)],
            "deployments": [
                {
                    "name": "http-a",
                    "pods": [{"node": "n1"}, {"node": "n2"}],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
                {
                    "name": "http-b",
                    "pods": ["n2", "n3"],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
                {
                    "name": "http-c",
                    "pods": ["n1", "n3"],
                    "allowed_nodes": ["n1", "n2", "n3"],
                },
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()

        self.assertTrue(data["feasible"])
        self.assertEqual(data["total_reserved_slots"], 3)
        self.assertEqual(
            {p["node"]: p["reserved_slots"] for p in data["reservation_plan"]},
            {"n1": 1, "n2": 1, "n3": 1},
        )
        self.assertEqual(set(data["shared_slot_nodes"]), {"n1", "n2", "n3"})

        # Every scenario must carry a valid full arrangement.
        self.assertEqual(len(data["scenarios"]), 3)
        for scenario in data["scenarios"]:
            self.assertTrue(scenario["recoverable"])
            plan = {p["node"]: p["reserved_slots"] for p in data["reservation_plan"]}
            for node, used in scenario["slots_used"].items():
                self.assertLessEqual(used, plan[node])
            for replacement in scenario["replacements"]:
                self.assertNotEqual(
                    replacement["target_node"], replacement["failed_node"]
                )
                self.assertNotEqual(
                    replacement["target_node"], replacement["from_node"]
                )

    def test_unrecoverable_end_to_end(self):
        for i in range(1, 5):
            self.commit_replicas(f"http-cap-{i}", 2)

        body = {
            "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
            "deployments": [
                {
                    "name": f"http-cap-{i}",
                    "pods": [{"node": "n1"}, {"node": "n3"}],
                    "allowed_nodes": ["n2"],
                }
                for i in range(1, 5)
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()

        self.assertFalse(data["feasible"])
        self.assertFalse(data["all_node_failures_recoverable"])
        self.assertEqual(set(data["unrecoverable_nodes"]), {"n1", "n3"})
        self.assertIn("n2", data["recoverable_nodes"])
        failed = {s["failed_node"]: s for s in data["scenarios"]}
        self.assertEqual(failed["n1"]["reason_code"], "insufficient_slot_capacity")
        self.assertGreaterEqual(len(failed["n1"]["unplaced_pods"]), 1)
        # Even the max-capacity plan is exposed.
        self.assertEqual(
            sum(p["reserved_slots"] for p in data["max_capacity_plan"]), 9
        )

    def test_preserve_spread_toggle_over_http(self):
        self.commit_replicas("http-toggle", 2)
        body = {
            "nodes": [{"name": "n1"}, {"name": "n2"}],
            "deployments": [
                {"name": "http-toggle", "pods": [{"node": "n1"}, {"node": "n2"}]}
            ],
        }

        strict = self.client.post(API_PATH, json=body).json()
        self.assertTrue(strict["preserve_spread"])
        self.assertFalse(strict["feasible"])

        stacked_body = dict(body, preserve_spread=False)
        stacked = self.client.post(API_PATH, json=stacked_body).json()
        self.assertFalse(stacked["preserve_spread"])
        self.assertTrue(stacked["feasible"])
        self.assertEqual(stacked["total_reserved_slots"], 2)

    def test_pod_count_mismatch_uses_snapshot_target(self):
        self.commit_replicas("http-count", 3)
        body = {
            "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
            "deployments": [
                {"name": "http-count", "pods": [{"node": "n1"}, {"node": "n2"}]}
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 422)
        data = response.json()
        self.assertEqual(data["code"], "pod_count_mismatch")
        self.assertEqual(data["errors"][0]["target_replicas"], 3)
        self.assertEqual(data["errors"][0]["submitted_pods"], 2)

    def test_duplicate_pod_nodes_rejected(self):
        self.commit_replicas("http-dup", 2)
        body = {
            "nodes": [{"name": "n1"}, {"name": "n2"}],
            "deployments": [
                {"name": "http-dup", "pods": [{"node": "n1"}, {"node": "n1"}]}
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 422)

    def test_unknown_snapshot_deployment_rejected(self):
        body = {
            "nodes": [{"name": "n1"}],
            "deployments": [
                {"name": "never-committed-xyz", "pods": []}
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "snapshot_targets_unavailable")

    def test_limit_eight_deployments_six_nodes_three_slots(self):
        # 7 nodes -> schema 422.
        response = self.client.post(
            API_PATH,
            json={
                "nodes": [{"name": f"n{i}"} for i in range(7)],
                "deployments": [
                    {"name": "x", "pods": []}
                ],  # target likely missing, but node limit fails first
            },
        )
        self.assertEqual(response.status_code, 422)

        # cap 4 -> 422.
        response = self.client.post(
            API_PATH,
            json={
                "nodes": [{"name": "n1", "max_reserved_slots": 4}],
                "deployments": [{"name": "x", "pods": []}],
            },
        )
        self.assertEqual(response.status_code, 422)

        # 9 deployments -> 422.
        response = self.client.post(
            API_PATH,
            json={
                "nodes": [{"name": "n1"}],
                "deployments": [
                    {"name": f"d{i}", "pods": []} for i in range(9)
                ],
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_trial_is_read_only(self):
        name = "http-readonly"
        self.commit_replicas(name, 2)
        before = self.client.get(f"/state?deployment={name}").json()["version"]

        body = {
            "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
            "deployments": [
                {
                    "name": name,
                    "pods": [{"node": "n1"}, {"node": "n2"}],
                    "allowed_nodes": ["n1", "n2", "n3"],
                }
            ],
        }
        response = self.client.post(API_PATH, json=body)
        self.assertEqual(response.status_code, 200, response.text)

        after = self.client.get(f"/state?deployment={name}").json()["version"]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
