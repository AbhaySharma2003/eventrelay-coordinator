"""Press run: python run.py [input_file.toml]

Reads the input file (default: eventrelay_input.toml), runs every issue
through EventRelay, and writes output/run-report.md and output/run-report.json.
"""

import sys
from pathlib import Path

from eventrelay.event_config import InputError
from eventrelay.runner import OUTCOME_LABELS, run


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    input_file = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "eventrelay_input.toml"
    try:
        report = run(input_file)
    except InputError as exc:
        print("The input file needs a few fixes before it can run:\n")
        for problem in exc.problems:
            print("  - " + problem)
        return 1
    event = report["event"]
    print(f"EventRelay run: {event['name']}")
    print(f"Language understanding: {report['language_understanding']}\n")
    for result in report["results"]:
        issue = result["issue"]
        where = f"{issue['issue_id']} {issue['department']} @ {issue['location']}" if issue else "not created"
        owner = f" (crew head: {issue['crew_head']})" if issue and issue["crew_head"] else ""
        print(f"  {result['number']}. {where}: {OUTCOME_LABELS.get(result['outcome'], result['outcome'])}{owner}")
    print("\nTotals: " + ", ".join(f"{OUTCOME_LABELS.get(k, k)} = {v}" for k, v in report["totals"].items()))
    print(f"Full report: {Path(report['output_dir']) / 'run-report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
