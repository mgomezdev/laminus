"""The one check a branch ruleset requires: decides whether a CI run's jobs add up to a pass.

Reads the run's `needs` (GitHub's `toJSON(needs)`) from $RESULTS, the event from $EVENT and a pull request's base branch
from $BASE_REF. Exits 0 to pass, 1 to fail.

Two tiers:
- A pull request into any branch but main (the develop gate): every job must have succeeded or been skipped. Jobs that
  only a release needs (orca-desktop when no desktop path changed) and every job of a docs-only change are skipped
  there on purpose. The `changes` filter itself must always succeed.
- A pull request into main, and every push (develop, main): every job must have succeeded. Nothing may skip, so a heavy
  suite gated off for develop pull requests can never pass a release by not running.
"""
import json
import os
import sys


def failures(needs: dict, event: str, base_ref: str) -> dict:
    strict = event != "pull_request" or base_ref == "main"
    allowed = ("success",) if strict else ("success", "skipped")
    bad = {job: n["result"] for job, n in needs.items() if n["result"] not in allowed}
    if "changes" in needs and needs["changes"]["result"] != "success":
        bad["changes"] = needs["changes"]["result"]          # the path filter may never be skipped
    return bad


def main() -> int:
    needs = json.loads(os.environ["RESULTS"])
    event, base_ref = os.environ.get("EVENT", ""), os.environ.get("BASE_REF", "")
    bad = failures(needs, event, base_ref)
    print(f"event={event} base={base_ref or '-'}")
    for job, n in sorted(needs.items()):
        print(f"  {job}: {n['result']}")
    print("failed:", bad or "none")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
