"""Operator status/reconciliation for a task budget. Never reset an old ledger."""

import argparse
import json
from pathlib import Path

from ruocun.session.task_budget import TaskBudget


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("--request", required=True)
    reconcile.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    budget = TaskBudget(args.config)
    if args.action == "reconcile":
        budget.reconcile(args.request, args.receipt)
    print(json.dumps(budget.status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
