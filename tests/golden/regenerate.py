"""Write the golden files for VIZ-10, once, deliberately.

Run this to regenerate after an INTENDED change to the renderer:

    uv run python tests/golden/regenerate.py

Then review the diff before committing — that diff is the point of golden files.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from workflow_engine.schema import load_definition  # noqa: E402
from workflow_engine.viz import (  # noqa: E402
    build_graph,
    build_hierarchy,
    hierarchy_to_dot,
    hierarchy_to_mermaid,
    to_dot,
    to_mermaid,
)

GOLDEN = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"

#: The four reference workflows VIZ-10 names, plus audit-check which is the
#: smallest real definition and catches formatting regressions cheaply.
WORKFLOWS = [
    "DocumentApproval.json",
    "Requisition.json",
    "Application.json",
    "InterviewRound.json",
    "audit-check.json",
    "Payment.json",
    "PaymentCharge.json",
    "ChargeAttempt.json",
]

#: Roots whose hierarchy tree is also a golden file.
HIERARCHIES = ["Requisition", "Payment"]


def main() -> int:
    by_name = {}
    for filename in WORKFLOWS:
        path = EXAMPLES / filename
        defn = load_definition(path)
        by_name[defn.name] = defn
        stem = path.stem

        (GOLDEN / f"{stem}.mmd").write_text(
            to_mermaid(build_graph(defn)) + "\n", encoding="utf-8"
        )
        (GOLDEN / f"{stem}.dot").write_text(
            to_dot(build_graph(defn)) + "\n", encoding="utf-8"
        )
        print(f"wrote {stem}.mmd, {stem}.dot")

    def resolve(name: str):
        return by_name[name]

    for root_name in HIERARCHIES:
        tree = build_hierarchy(root_name, resolve=resolve)
        (GOLDEN / f"{root_name}.hierarchy.mmd").write_text(
            hierarchy_to_mermaid(tree) + "\n", encoding="utf-8"
        )
        (GOLDEN / f"{root_name}.hierarchy.dot").write_text(
            hierarchy_to_dot(tree) + "\n", encoding="utf-8"
        )
        print(f"wrote {root_name}.hierarchy.mmd, {root_name}.hierarchy.dot")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
