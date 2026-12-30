"""Write status.json from a real run of the test suite.

Every value comes from the run itself: the test counts from unittest's own summary, the
coverage figure from the coverage package over the same run, the commit and run id from the
CI environment. Nothing is typed in by hand, and if something cannot be measured it is
written as null rather than filled with a guess.
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES = "yoho,tools"

RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
FAILED = re.compile(r"^FAILED \((.*)\)$", re.M)
OK_SKIPPED = re.compile(r"^OK \(skipped=(\d+)", re.M)


def git_commit() -> str | None:
    sha = os.environ.get("STATUS_COMMIT") or os.environ.get("GITHUB_SHA")
    if sha:
        return sha
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip() or None
    except Exception:
        return None


def run_suite() -> dict:
    """Run the suite under coverage exactly the way CI does, and read the numbers back."""
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    run = subprocess.run(
        [sys.executable, "-m", "coverage", "run", f"--source={SOURCES}",
         "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-q"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
    )
    output = (run.stdout or "") + (run.stderr or "")
    ran = RAN.search(output)
    total = int(ran.group(1)) if ran else None

    failed = None
    skipped = 0
    m = FAILED.search(output)
    if m:
        failed = 0
        for part in m.group(1).split(","):
            name, _, count = part.strip().partition("=")
            if name in ("failures", "errors"):
                failed += int(count or 0)
            elif name == "skipped":
                skipped = int(count or 0)
    elif OK_SKIPPED.search(output):
        failed = 0
        skipped = int(OK_SKIPPED.search(output).group(1))
    elif re.search(r"^OK$", output, re.M):
        failed = 0

    percent = statements = covered = None
    rep = subprocess.run(
        [sys.executable, "-m", "coverage", "report"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
    )
    for line in reversed((rep.stdout or "").splitlines()):
        fields = line.split()
        if len(fields) == 4 and fields[0] == "TOTAL":
            try:
                statements = int(fields[1])
                missing = int(fields[2])
                covered = statements - missing
                percent = round(float(fields[3].rstrip("%")), 1)
            except ValueError:
                pass
            break

    passed = None
    if total is not None and failed is not None:
        passed = total - failed - skipped
    return {
        "total": total, "passed": passed, "failed": failed, "skipped": skipped,
        "exit": run.returncode,
        "coverage": {"lines": percent, "statements": statements, "covered": covered},
    }


def main() -> int:
    measured = run_suite()
    run_id = os.environ.get("STATUS_RUN_ID") or os.environ.get("GITHUB_RUN_ID")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo = os.environ.get("GITHUB_REPOSITORY", "moamen-altanahy/yoho-protocol-bot")
    payload = {
        "app": "yoho-protocol-bot",
        "available": True,
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "commit": git_commit(),
        "runId": run_id,
        "runUrl": f"{server}/{repo}/actions/runs/{run_id}" if run_id else None,
        "python": platform.python_version(),
        "tests": {
            "total": measured["total"],
            "passed": measured["passed"],
            "failed": measured["failed"],
            "skipped": measured["skipped"],
        },
        "coverage": measured["coverage"],
        "ci_state": {"status": "success" if measured["failed"] == 0 else "failed"},
    }
    (ROOT / "status.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))
    # A red suite never publishes: the card keeps the last green numbers and its own
    # comparison against the repository head shows that the code has moved on.
    if measured["failed"] is None or measured["failed"] > 0 or measured["total"] is None:
        print("suite did not pass; status.json is not published", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
