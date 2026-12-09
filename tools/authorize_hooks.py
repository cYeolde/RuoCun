"""Inspect and explicitly approve a Hook version. Run as the operator, never as an Agent tool."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from ruocun.hooks.hooks import HookFileRef, loadHooks
from ruocun.hooks.policy import HookExecutionPolicy, grantHook, specDigest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--state-root", type=Path,
                        default=Path(os.environ.get("RUOCUN_STATE_ROOT", str(Path.home() / ".ruocun"))))
    parser.add_argument("--hooks", type=Path, required=True, help="Hook configuration to inspect")
    parser.add_argument("--plugin-root", help="Must match the configured plugin root, if any")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("inspect")
    approve = sub.add_parser("grant")
    approve.add_argument("--digest", required=True, help="Exact digest shown by inspect")
    approve.add_argument("--resource", type=Path, action="append", required=True,
                         help="Pin all scripts, config and verifier dependencies; repeat as needed")
    approve.add_argument("--env-allow", action="append", default=[])
    approve.add_argument("--allow-network", action="store_true")
    approve.add_argument("--unsandboxed", action="store_true", help="Explicitly trust unrestricted host execution")
    args = parser.parse_args()
    workspace = args.cwd.resolve(strict=True)
    if not args.hooks.is_file():
        parser.error("Hook configuration file does not exist")
    specs = loadHooks([HookFileRef(args.hooks, args.plugin_root)])
    if args.action == "inspect":
        print(json.dumps([{"digest": specDigest(spec, workspace), "spec": asdict(spec)} for spec in specs],
                         ensure_ascii=False, indent=2))
        return
    selected = [spec for spec in specs if specDigest(spec, workspace) == args.digest]
    if len(selected) != 1:
        parser.error("Expected exactly one Hook matching the reviewed digest; inspect current configuration again")
    policy = HookExecutionPolicy(args.state_root.resolve() / "hook-control/grants.json")
    key = grantHook(policy, selected[0], workspace, args.resource, env_allow=args.env_allow,
                    sandbox=not args.unsandboxed, no_network=not args.allow_network)
    print(json.dumps({"granted": key, "policy": str(policy.file), "sandbox": not args.unsandboxed,
                      "noNetwork": not args.allow_network}, ensure_ascii=False))


if __name__ == "__main__":
    main()
