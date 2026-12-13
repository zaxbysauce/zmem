"""Broker CLI — the launcher's remote-mode hook entry (issue #287).

Reads one hook payload JSON document on stdin, serves the moment through
``fleet.broker.handle_event``, and prints the envelope in the SAME
sentinel-wrapped form the bash hooks print (``<<<ZMEM_JSON>>>…<<<END>>>``,
zmem-recall.sh:145) so the launcher's existing ``extractPayload`` /
envelope machinery parses it unchanged (the neutralization already
happened inside the broker).  Exit code is ALWAYS 0 — the fail-open
contract belongs to the broker; diagnostics go to stderr only.

With ``--await-delivery``, stdin carries the payload's byte length, a newline,
the payload, and one launcher confirmation byte after stdout is flushed.
The broker can credit a reservation only on a positive confirmation.

Both stdio streams are pinned to UTF-8 at the single process entry (the
storelib/cli.py pattern): the launcher writes the payload as UTF-8 bytes
and a bare ``sys.stdin.read()`` would decode them with the process locale
codec — cp1252 on a default Windows install — discarding the whole
payload on a cp1252-undefined byte and mojibake-ing prompts otherwise,
while an ``ensure_ascii=False`` envelope containing non-Latin-1 text
would raise UnicodeEncodeError mid-write and drop the entire
additionalContext.

Usage (the launcher spawns this with the resolved python):
    python skills/memory/scripts/fleet/broker_cli.py <EventName> < payload.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Callable

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_MAX_HOOK_INPUT_BYTES = 256 * 1024  # Same input cap as hooks/zmem-launch.js.
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fleet import broker  # noqa: E402  (after the sys.path bootstrap)


def main(argv: list[str]) -> int:
    event = argv[1] if len(argv) > 1 else ""
    await_delivery = argv[2:] == ["--await-delivery"]
    try:
        if await_delivery:
            header = sys.stdin.buffer.readline(9)
            size = header.removesuffix(b"\n")
            if not header.endswith(b"\n") or not size.isdigit() or int(size) > _MAX_HOOK_INPUT_BYTES:
                raise ValueError("invalid launcher payload length")
            raw_bytes = sys.stdin.buffer.read(int(size))
            if len(raw_bytes) != int(size):
                raise ValueError("incomplete launcher payload")
        else:
            raw_bytes = sys.stdin.buffer.read()
        raw = raw_bytes.decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception as exc:  # noqa: BLE001 - malformed stdin fails open
        print(f"broker_cli: unreadable payload: {exc}", file=sys.stderr)
        payload = {}

    output_attempted = False
    output_flushed = False
    pending_observation: Callable[[], None] | None = None

    def defer_observation(observation: Callable[[], None]) -> None:
        nonlocal pending_observation
        pending_observation = observation

    def write_envelope(envelope: dict[str, str]) -> bool:
        nonlocal output_attempted, output_flushed
        output_attempted = True
        output_flushed = False
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # noqa: BLE001 - best effort
            pass
        body = json.dumps(envelope, ensure_ascii=False)
        # The sentinel wrap the launcher's extractPayload requires; the broker
        # already neutralized fence markers inside the payload text.
        sys.stdout.write("<<<ZMEM_JSON>>>" + body + "<<<END>>>\n")
        sys.stdout.flush()
        output_flushed = True
        return await_delivery and sys.stdin.buffer.read(1) == b"1"

    try:
        envelope = broker.handle_event(
            event, payload, output_callback=write_envelope,
            defer_observation=defer_observation)
    except Exception as exc:  # noqa: BLE001 - the hook contract is fail-open
        print(f"broker_cli: broker failure: {exc}", file=sys.stderr)
        envelope = {"additionalContext": ""}
    if not output_attempted:
        write_envelope(envelope)
    if output_flushed and pending_observation is not None:
        pending_observation()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
