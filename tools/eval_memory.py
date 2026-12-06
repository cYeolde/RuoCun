"""Explicit local A/B entry point; see study/MEMORY-ENGINEERING.md."""

import argparse
import json
from pathlib import Path

from ruocun.memory.evaluation import calibrate, evaluateMemory


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--human-labels", type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    report = evaluateMemory(manifest, base=args.manifest.resolve().parent, output=args.output)
    if args.human_labels:
        report["human_agreement"] = calibrate(report, json.loads(args.human_labels.read_text(encoding="utf-8")))
        (args.output / "scorecard.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report["modes"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
