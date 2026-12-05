"""CLI option placement and lease contracts for capture backlog commands."""
from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

from contextlib import nullcontext
from unittest.mock import patch

from _capture_backlog_support import BacklogCase, cli
from storelib import capture_backlog


class CaptureBacklogCliTests(BacklogCase):
    def test_no_auto_rekey_supported_before_and_after_each_backlog_command(self):
        commands = {
            "status": ["--json"],
            "replay": ["--limit", "1", "--json"],
            "retry": ["--op-id", "00000000-0000-4000-8000-000000000001", "--json"],
        }
        for command, options in commands.items():
            for placement in ("parent", "child"):
                with self.subTest(command=command, placement=placement):
                    if placement == "parent":
                        args = ["capture-backlog", "--no-auto-rekey", command, *options]
                    else:
                        args = ["capture-backlog", command, "--no-auto-rekey", *options]
                    retry_result = (
                        patch.object(capture_backlog, "retry", return_value=True)
                        if command == "retry" else nullcontext()
                    )
                    with retry_result, patch.object(
                        cli, "_acquire_writer_lease", wraps=cli._acquire_writer_lease
                    ) as acquire, patch.object(
                        cli, "_auto_near_miss_rekey", wraps=cli._auto_near_miss_rekey
                    ) as auto_rekey:
                        code, out, err = self.run_cli(*args)
                    self.assertEqual(code, 0, (args, out, err))
                    self.assertTrue(
                        any(call.kwargs.get("force_off") is True
                            for call in auto_rekey.call_args_list),
                        "--no-auto-rekey must reach the auto-rekey guard",
                    )
                    if command == "status":
                        acquire.assert_not_called()
                    else:
                        acquire.assert_called_once()


if __name__ == "__main__":
    import unittest

    unittest.main()
