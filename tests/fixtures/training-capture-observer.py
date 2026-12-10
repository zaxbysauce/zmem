"""Observer substituted for the detached adapter integration test only."""

import argparse
import json
import os
import sys
from pathlib import Path


INPUT_LIMIT = 256 * 1024


def publish(root, action, kind, record):
    target = root / f"{action}.{kind}.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(record) + "\n", encoding="utf-8")
    temporary.replace(target)


def inspect_input(raw, action):
    if len(raw) > INPUT_LIMIT:
        return {"stage": "stdin-limit", "decoded": False}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"stage": "stdin-encoding", "decoded": False}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        return {"stage": "stdin-json", "decoded": True, "jsonOffset": error.pos}
    except (RecursionError, ValueError) as error:
        return {"stage": "stdin-json", "decoded": True, "error": type(error).__name__}
    if not isinstance(payload, dict) or payload.get("action") != action:
        return {"stage": "action-mismatch", "decoded": True}
    return {"stage": "complete", "decoded": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--action", choices=("observe", "snapshot"), required=True)
    action = parser.parse_known_args()[0].action
    root = Path(os.environ["ZMEM_CAPTURE_TEST_ROOT"])
    entry = {
        "action": action,
        "hookFinished": (root / "hook-finished").is_file(),
    }
    publish(root, action, "entry", entry)
    try:
        raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    except OSError as error:
        result = {**entry, "stage": "stdin-read", "error": type(error).__name__}
    else:
        read = {**entry, "bytesRead": len(raw)}
        publish(root, action, "read", read)
        result = {**read, **inspect_input(raw, action)}
    publish(root, action, "result", result)
    if result["stage"] == "complete":
        print("{}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
