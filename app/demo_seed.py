"""Idempotent demo targets so the /docs trial examples work out of the box.

Only ``replicas`` are committed, through the same transactional claim
service as any other write, so the trial reads them from a genuine
committed SQLite snapshot. Seeding can be disabled with
``SLOT_TRIAL_SEED=0``.
"""

from __future__ import annotations

import os

from .db import connect
from .service import load_state, submit_claim

SEED_MANAGER = "slot-trial-seed"

#: Deployment name -> committed target replicas.
DEMO_TARGET_REPLICAS: dict[str, int] = {
    # Triangle sharing example: three 2-replica Deployments.
    "slot-demo-a": 2,
    "slot-demo-b": 2,
    "slot-demo-c": 2,
    # Capacity shortfall example: four 2-replica Deployments.
    "slot-cap-1": 2,
    "slot-cap-2": 2,
    "slot-cap-3": 2,
    "slot-cap-4": 2,
}


def seed_demo_data(db_path: str) -> list[str]:
    """Commit missing demo replica targets. Returns newly seeded names."""

    if os.getenv("SLOT_TRIAL_SEED", "1").strip().lower() in {"0", "false", "no"}:
        return []

    conn = connect(db_path)
    seeded: list[str] = []
    try:
        for name, replicas in DEMO_TARGET_REPLICAS.items():
            # Read-only check on a fresh connection state; submit_claim opens
            # its own BEGIN IMMEDIATE transaction.
            version, values, _owners = load_state(conn, name)
            if version > 0 and "replicas" in values:
                continue
            submit_claim(
                conn,
                deployment=name,
                manager=SEED_MANAGER,
                declared_values={"replicas": replicas},
                takeover=False,
            )
            seeded.append(name)
    finally:
        conn.close()
    return seeded
