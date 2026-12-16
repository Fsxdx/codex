"""Finite command for native run_in_background. No messages or subscriptions."""

import json
import sys

from fleet import wait

if __name__ == "__main__":
    if len(sys.argv) != 5:
        raise SystemExit("usage: wait_turn.py HOST THREAD_ID TURN_ID SECONDS")
    result = wait(*sys.argv[1:4], int(sys.argv[4]))
    result.pop("user", None)
    print(json.dumps(result, ensure_ascii=False))
    status = result["status"]
    raise SystemExit(
        0 if status == "completed" else 75 if status == "inProgress" else 1
    )
