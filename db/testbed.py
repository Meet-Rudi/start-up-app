#!/usr/bin/env python3
"""
The testbed tenant on the platform database: one command per step (decision #57).

    python db/testbed.py status     does rudi-testbed exist, its rows per seeded table (reads only)
    python db/testbed.py seed       create the testbed and its fixture rows where missing
    python db/testbed.py check      seed, then the live scenario on the testbed, step by step

It invokes the Lambda meetrudi-internal-prod-db-testbed with the rudi-deployer profile: the
database credentials stay in Secrets Manager, which only the Lambda's role can read. Deploy it
first with `python deploy.py db-testbed` (and again after adding a seeder: the Lambda runs the
code it was deployed with).

Every write goes to the synthetic tenant rudi-testbed only (CLAUDE.md §8, rule a): the Lambda
refuses any other before it is sent. The answer holds ids, counts and outcome words.

Exit code 0 when the step succeeded, 1 when it did not.
"""

import json
import os
import shutil
import subprocess
import sys

FUNCTION = "meetrudi-internal-prod-db-testbed"
REGION = "eu-central-1"
PROFILE = "rudi-deployer"
ACTIONS = ("status", "seed", "check")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# The invoke's answer is written here (inside the repository, git-ignored) and removed once read.
WORK_DIR = os.path.join(ROOT, ".work", "db-testbed")


def _usage() -> None:
    print(__doc__.strip().split("\n\n")[1])
    sys.exit(2)


def main() -> None:
    args = sys.argv[1:]
    if len(args) != 1 or args[0] not in ACTIONS:
        _usage()
    event = {"action": args[0]}

    os.makedirs(WORK_DIR, exist_ok=True)
    out = os.path.join(WORK_DIR, f"result-{os.getpid()}.json")
    cmd = [
        shutil.which("aws") or "aws", "lambda", "invoke",
        "--function-name", FUNCTION,
        "--payload", json.dumps(event),
        "--cli-binary-format", "raw-in-base64-out",
        "--cli-read-timeout", "320",
        "--region", REGION,
        "--profile", PROFILE,
        out,
    ]  # fmt: skip
    print(f"> {FUNCTION} {json.dumps(event)}")
    try:
        done = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if done.returncode != 0:
            print("!! the invoke failed:", (done.stderr or done.stdout).strip())
            print("   Is the Lambda deployed?  python deploy.py db-testbed")
            sys.exit(1)
        with open(out, encoding="utf-8") as fh:
            result = json.load(fh)
    finally:
        if os.path.exists(out):
            os.remove(out)
    print(json.dumps(result, indent=2))
    sys.exit(0 if isinstance(result, dict) and result.get("ok") else 1)


if __name__ == "__main__":
    main()
