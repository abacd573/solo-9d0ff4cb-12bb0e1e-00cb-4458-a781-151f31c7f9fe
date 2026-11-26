#!/usr/bin/env python3
"""End-to-end checks for the read-only reserved-slot trial API.

Only the Python standard library is used. Target replica counts are first
committed through POST /claims so the trial genuinely reads them from a
committed SQLite snapshot.

It specifically demonstrates the two required real-world cases:
* the same reserved slot being shared by different node-failure scenarios;
* a failure that remains unrecoverable even when every node is full.

Usage:
    python scripts/verify_slot_trial.py [base_url]
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
API_PATH = "/api/v1/reservation-trials"
failures: list[str] = []
checks = 0


def check(name: str, condition: bool, detail: Any = "") -> None:
    global checks
    checks += 1
    if condition:
        print(f"PASS  {name}")
    else:
        failures.append(name)
        print(f"FAIL  {name}\n      detail={detail!r}")


def request(
    method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8")
        try:
            return error.code, json.loads(raw)
        except json.JSONDecodeError:
            return error.code, {"raw": raw}


def wait_for_health(retries: int = 30) -> None:
    for attempt in range(retries):
        try:
            status, body = request("GET", "/health")
            if status == 200 and body.get("status") == "ok":
                print(f"service healthy at {BASE_URL}")
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit(f"service at {BASE_URL} did not become healthy")


def commit_replicas(run_id: str, key: str, replicas: int) -> str:
    name = f"verify-{run_id}-{key}"
    status, body = request(
        "POST",
        "/claims",
        {"manager": "slot-verify", "deployment": name, "replicas": replicas},
    )
    assert status == 200, (status, body)
    return name


def trial(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return request("POST", API_PATH, body)


def validate_arrangements(data: dict[str, Any], label: str) -> None:
    """Independently re-check every returned replacement arrangement."""

    plan = {p["node"]: p["reserved_slots"] for p in data["reservation_plan"]}
    allowed = {
        dep["name"]: set(dep.get("allowed_nodes") or [n["name"] for n in body_nodes])
        for dep in body_deployments_holder["deps"]
    }
    initial_nodes = {
        dep["name"]: [p["node"] if isinstance(p, dict) else p for p in dep["pods"]]
        for dep in body_deployments_holder["deps"]
    }

    for scenario in data["scenarios"]:
        failed = scenario["failed_node"]
        used = {node: 0 for node in plan}
        for repl in scenario["replacements"]:
            dep = repl["deployment"]
            check(
                f"{label}/{failed}/{dep}: target is a surviving node",
                repl["target_node"] != failed,
                repl,
            )
            check(
                f"{label}/{failed}/{dep}: target is allowed",
                repl["target_node"] in allowed[dep],
                repl,
            )
            surviving_occupied = {
                node for node in initial_nodes[dep] if node != failed
            }
            check(
                f"{label}/{failed}/{dep}: keeps same-Deployment spread",
                repl["target_node"] not in surviving_occupied,
                repl,
            )
            used[repl["target_node"]] += 1
        for node, count in used.items():
            check(
                f"{label}/{failed}: slots on {node} within plan",
                count <= plan[node],
                {"used": count, "reserved": plan[node]},
            )
            check(
                f"{label}/{failed}: slots_used report matches arrangements",
                scenario["slots_used"].get(node) == count,
                {"reported": scenario["slots_used"], "computed": used},
            )


# Mutable holder so validate_arrangements can see the last request topology.
body_nodes: list[dict[str, Any]] = []
body_deployments_holder: dict[str, list[dict[str, Any]]] = {"deps": []}


def main() -> int:
    wait_for_health()
    run_id = uuid.uuid4().hex[:8]

    # ---- Commit target replica counts in the SQLite snapshot --------------
    tri = [commit_replicas(run_id, f"tri-{k}", 2) for k in ("a", "b", "c")]
    cap = [commit_replicas(run_id, f"cap-{i}", 2) for i in range(1, 5)]
    single = commit_replicas(run_id, "single", 2)

    # ---- Case 1: cross-failure slot sharing (triangle) --------------------
    print("\n== case 1: minimum plan with cross-failure sharing ==")
    triangle_body = {
        "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
        "deployments": [
            {
                "name": tri[0],
                "pods": [{"name": "a1", "node": "n1"}, {"name": "a2", "node": "n2"}],
                "allowed_nodes": ["n1", "n2", "n3"],
            },
            {
                "name": tri[1],
                "pods": ["n2", "n3"],
                "allowed_nodes": ["n1", "n2", "n3"],
            },
            {
                "name": tri[2],
                "pods": ["n1", "n3"],
                "allowed_nodes": ["n1", "n2", "n3"],
            },
        ],
    }
    body_nodes = triangle_body["nodes"]
    body_deployments_holder["deps"] = triangle_body["deployments"]
    status, data = trial(triangle_body)
    check("triangle returns 200", status == 200, data)
    if status == 200:
        check("triangle feasible", data["feasible"] is True, data)
        check("triangle minimum total = 3", data["total_reserved_slots"] == 3, data)
        plan = {p["node"]: p["reserved_slots"] for p in data["reservation_plan"]}
        check("triangle plan = one slot each", plan == {"n1": 1, "n2": 1, "n3": 1}, plan)
        check(
            "all three slots shared by >=2 failure scenarios",
            set(data["shared_slot_nodes"]) == {"n1", "n2", "n3"},
            data["slot_sharing"],
        )
        sharing = {s["node"]: s for s in data["slot_sharing"]}
        for node in ("n1", "n2", "n3"):
            check(
                f"{node} used in exactly two alternative failures",
                sharing[node]["shared_by_scenario_count"] == 2,
                sharing[node],
            )
        validate_arrangements(data, "triangle")
        versions = data["snapshot"]["deployment_versions"]
        check(
            "all targets read from committed snapshot versions >= 1",
            all(versions.get(name, 0) >= 1 for name in tri),
            versions,
        )

    # ---- Case 1b: a single slot shared by two failures --------------------
    print("\n== case 1b: one n3 slot shared by n1/n2 failures ==")
    one_body = {
        "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
        "deployments": [
            {
                "name": single,
                "pods": [{"node": "n1"}, {"node": "n2"}],
                "allowed_nodes": ["n1", "n2", "n3"],
            }
        ],
    }
    body_nodes = one_body["nodes"]
    body_deployments_holder["deps"] = one_body["deployments"]
    status, data = trial(one_body)
    check("one-slot returns 200", status == 200, data)
    if status == 200:
        check("one-slot feasible", data["feasible"] is True, data)
        check("one-slot total = 1", data["total_reserved_slots"] == 1, data)
        plan = {p["node"]: p["reserved_slots"] for p in data["reservation_plan"]}
        check("only n3 gets the slot", plan == {"n1": 0, "n2": 0, "n3": 1}, plan)
        check("n3 is a cross-failure shared node", data["shared_slot_nodes"] == ["n3"])
        validate_arrangements(data, "one-slot")

    # ---- Case 2: unrecoverable even with every node full ------------------
    print("\n== case 2: unrecoverable capacity shortfall ==")
    cap_body = {
        "nodes": [
            {"name": "n1", "max_reserved_slots": 3},
            {"name": "n2", "max_reserved_slots": 3},
            {"name": "n3", "max_reserved_slots": 3},
        ],
        "deployments": [
            {
                "name": name,
                "pods": [{"name": f"p{i}a", "node": "n1"}, {"name": f"p{i}b", "node": "n3"}],
                "allowed_nodes": ["n2"],
            }
            for i, name in enumerate(cap, start=1)
        ],
    }
    body_nodes = cap_body["nodes"]
    body_deployments_holder["deps"] = cap_body["deployments"]
    status, data = trial(cap_body)
    check("capacity case returns 200 (trial outcome, not HTTP error)", status == 200, data)
    if status == 200:
        check("capacity case reports infeasible", data["feasible"] is False, data)
        check(
            "unrecoverable scenarios are n1 and n3",
            set(data["unrecoverable_nodes"]) == {"n1", "n3"},
            data["unrecoverable_nodes"],
        )
        check("n2 failure stays recoverable", data["recoverable_nodes"] == ["n2"])
        check(
            "max-capacity plan totals 9 slots",
            sum(p["reserved_slots"] for p in data["max_capacity_plan"]) == 9,
            data["max_capacity_plan"],
        )
        scenarios = {s["failed_node"]: s for s in data["scenarios"]}
        for node in ("n1", "n3"):
            scenario = scenarios[node]
            check(
                f"{node} diagnosed as slot-capacity shortfall",
                scenario["reason_code"] == "insufficient_slot_capacity",
                scenario,
            )
            check(
                f"{node} leaves at least one replica unplaced at full caps",
                len(scenario["unplaced_pods"]) >= 1,
                scenario["unplaced_pods"],
            )
            check(
                f"{node} best effort fills all 3 n2 slots",
                scenario["slots_used"]["n2"] == 3,
                scenario["slots_used"],
            )
            check(f"{node} marked unrecoverable", scenario["recoverable"] is False)

    # ---- Validation / snapshot contract -----------------------------------
    print("\n== validation and snapshot contract ==")
    status, data = trial(
        {
            "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
            "deployments": [
                {"name": tri[0], "pods": [{"node": "n1"}]}  # target is 2
            ],
        }
    )
    check("pod count != snapshot target -> 422", status == 422, data)
    check("structured pod_count_mismatch code", data.get("code") == "pod_count_mismatch", data)

    status, data = trial(
        {
            "nodes": [{"name": "n1"}, {"name": "n2"}],
            "deployments": [
                {"name": tri[0], "pods": [{"node": "n1"}, {"node": "n1"}]}
            ],
        }
    )
    check("same-Deployment duplicate node -> 422", status == 422, data)

    status, data = trial(
        {
            "nodes": [{"name": "n1"}],
            "deployments": [{"name": f"missing-{run_id}", "pods": []}],
        }
    )
    check("missing committed target -> 422", status == 422, data)
    check(
        "missing target uses snapshot error code",
        data.get("code") == "snapshot_targets_unavailable",
        data,
    )

    status, _ = trial(
        {
            "nodes": [{"name": f"n{i}"} for i in range(7)],
            "deployments": [{"name": "x", "pods": []}],
        }
    )
    check("more than 6 nodes -> 422", status == 422)

    status, _ = trial(
        {
            "nodes": [{"name": "n1", "max_reserved_slots": 4}],
            "deployments": [{"name": "x", "pods": []}],
        }
    )
    check("more than 3 slots/node -> 422", status == 422)

    status, _ = trial(
        {
            "nodes": [{"name": "n1"}],
            "deployments": [{"name": f"d{i}", "pods": []} for i in range(9)],
        }
    )
    check("more than 8 deployments -> 422", status == 422)

    # ---- Read-only guarantee ---------------------------------------------
    before_status, before = request("GET", f"/state?deployment={single}")
    before_version = before.get("version")
    status, data = trial(one_body)
    after_status, after = request("GET", f"/state?deployment={single}")
    check(
        "trial does not change committed deployment version",
        status == 200 and before_status == 200 and after_status == 200
        and before_version == after.get("version"),
        {"before": before_version, "after": after.get("version")},
    )

    # ---- Docs surface -----------------------------------------------------
    try:
        with urllib.request.urlopen(BASE_URL + "/docs", timeout=10) as response:
            docs_status = response.status
            docs_html = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        docs_status = error.code
        docs_html = ""
    check("/docs is reachable", docs_status == 200 and "swagger" in docs_html.lower())
    openapi_status, openapi = request("GET", "/openapi.json")
    check(
        "trial path is documented in openapi.json",
        openapi_status == 200 and API_PATH in openapi.get("paths", {}),
        openapi_status,
    )

    print(f"\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print(f"FAILURES ({len(failures)}): {failures}")
        return 1
    print("ALL SLOT TRIAL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
