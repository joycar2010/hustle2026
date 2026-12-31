#!/usr/bin/env python3
"""Run one isolated BTC Paper A/B profile.

Usage: ``python scripts/run_paper_profile.py A`` (or ``B``).
The process writes to ``data/paper_<profile>.db`` and never enables the live
execution gate.  Existing production ``trades.db`` is left untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.paper_profiles import get_profile, profile_env  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="run isolated BTC Paper A/B")
    parser.add_argument("profile", choices=("A", "B"), type=str.upper)
    parser.add_argument("--asset", default="BTC")
    parser.add_argument("--once", action="store_true", help="run one worker cycle")
    args = parser.parse_args()

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / f"paper_{args.profile.lower()}.db"
    profile = get_profile(args.profile)
    env = os.environ.copy()
    env.update(profile_env(profile.name, db_path))
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")

    manifest = data_dir / f"paper_{args.profile.lower()}_profile.json"
    manifest.write_text(
        json.dumps(
            {
                "profile": profile.name,
                "description": profile.description,
                "db_path": str(db_path),
                "live_enabled": False,
                "env": dict(profile.env),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    command = [sys.executable, "-m", "bot.main"]
    if args.asset:
        command.extend(["--asset", args.asset])
    if args.once:
        command.append("--once")
    print(f"Paper {profile.name}: {profile.description}")
    print(f"ledger: {db_path}")
    print("live execution: disabled")
    return subprocess.call(command, cwd=ROOT, env=env)


if __name__ == "__main__":
    raise SystemExit(main())

