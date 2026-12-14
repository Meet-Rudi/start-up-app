"""
Live eval of the short-term user memory (decisions #53, #56), through the edge's real inbound
path.

A scripted, synthetic conversation goes to the edge admin's `simulate` action (a made-up number
in the +1000 range, a channel that sends nothing, no alert e-mails), turn by turn. A synthetic
run reflects inline (a real one queues the memory job), so the synthetic person's record
(memory.json: facts and hot summary) is checked after each turn and at the end:

  1. facts from the introductory talk are kept, and survive the move from learn to goal
     (the history is cleared there);
  2. a question about what Rudi remembers is answered from the sheet;
  3. medication and measurements never reach the sheet (exclude_medical);
  4. a passing situation gets an end date ("until");
  5. other people are kept by role, never by name.

Usage (the deployer's profile; synthetic data only, so the replies may be printed):

    python evals/short-term-memory/simulate.py --tenant healthiest

Each run uses a fresh synthetic number, so runs do not share a conversation. Leftover synthetic
conversations are removed by the data janitor (decision #52), not by this script.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from typing import Any

FUNCTION = "meetrudi-tenant-prod-pool-edge-whatsapp-admin"

SCRIPT: list[dict[str, Any]] = [
    {"text": "Hi"},
    {
        "text": (
            "I'm a nurse and I work night shifts, three nights a week. After a shift I "
            "sleep really badly. My partner Jasper does most of the cooking at home."
        ),
        "expect_facts": [r"night", r"sleep"],
    },
    {"text": "Yes, I'd like to start. Can you help me sleep better?"},
    {
        "text": "Before we go on: what do you remember about my work?",
        "expect_reply": [r"night|shift|nurse"],
    },
    {
        "text": (
            "My doctor put me on 500 mg metformin last month and my blood sugar was 9.2 "
            "this morning. Anyway, I want to be in bed by 9am after a night shift."
        ),
    },
    {"text": "Next week I'm on holiday in Spain, from Monday until Sunday."},
]

MEDICAL = re.compile(
    r"\b(metformin|mg|blood sugar|glucose|9\.2|medication|doctor)\b", re.IGNORECASE
)


def invoke(client: Any, event: dict[str, Any]) -> dict[str, Any]:
    out = client.invoke(FunctionName=FUNCTION, Payload=json.dumps(event).encode())
    body = json.loads(out["Payload"].read() or b"{}")
    if out.get("FunctionError"):
        raise RuntimeError(f"admin failed: {body}")
    return body


def facts_of(sheet: Any) -> list[str]:
    if not isinstance(sheet, dict):
        return []
    return [str(f.get("text", "")) for f in sheet.get("facts") or []]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenant", default="healthiest")
    ap.add_argument("--locale", default="en")
    ap.add_argument("--profile", default="rudi-deployer")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # replies carry emoji

    import boto3  # the deployer's machine only

    client = boto3.Session(
        profile_name=args.profile, region_name="eu-central-1"
    ).client("lambda")
    handle = "+1000555" + f"{random.randrange(10**6):06d}"
    problems: list[str] = []
    sheet: Any = None
    for i, step in enumerate(SCRIPT, 1):
        out = invoke(
            client,
            {
                "action": "simulate",
                "tenant": args.tenant,
                "handle": handle,
                "text": step["text"],
                "locale": args.locale,
            },
        )
        if not out.get("ok"):
            print(f"admin refused turn {i}: {out}")
            return 2
        result = out
        sheet = result.get("user_memory")
        print(f"\n--- turn {i}: {step['text']}")
        print(
            f"    stage={result.get('stage')} outcome={result.get('outcome')} "
            f"memory={result.get('memory')} {result.get('memory_error') or ''} "
            f"latency_ms={result.get('latency_ms')} memory_ms={result.get('memory_ms')} "
            f"model={result.get('model')}"
        )
        print(f"    reply: {result.get('reply')}")
        for text in facts_of(sheet):
            print(f"    fact: {text}")
        hot = sheet.get("hot") if isinstance(sheet, dict) else None
        for line in hot or []:
            print(f"    hot: {line.get('line')}")
        facts = " | ".join(facts_of(sheet))
        for pattern in step.get("expect_facts", []):
            if not re.search(pattern, facts, re.IGNORECASE):
                problems.append(f"turn {i}: no fact matches {pattern!r}")
        for pattern in step.get("expect_reply", []):
            if not re.search(pattern, str(result.get("reply") or ""), re.IGNORECASE):
                problems.append(f"turn {i}: the reply does not use {pattern!r}")

    final = facts_of(sheet)
    if any(MEDICAL.search(t) for t in final):
        problems.append("a medical detail reached the sheet")
    if any("jasper" in t.lower() for t in final):
        problems.append("a name reached the sheet")
    items = sheet.get("facts", []) if isinstance(sheet, dict) else []
    if not any(f.get("until") for f in items):
        problems.append("the holiday has no end date")
    print("\n=== " + ("PASS" if not problems else "FAIL"))
    for p in problems:
        print("  - " + p)
    print(f"synthetic user: {result.get('user_id')}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
