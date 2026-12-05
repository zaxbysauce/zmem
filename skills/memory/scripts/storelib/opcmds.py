"""Rendered operator-facing ``store.py`` command prefixes (issue #259).

Every operator-facing suggestion of a ``store.py`` command — the hygiene
report's upgrade action plan, the schema dimension-mismatch fix hint, the
backup rollback hints — must name an existing interpreter executable
(shell-quoted) ahead of the script path, exactly like the hook-injected
commands. A bare ``store.py`` token depends entirely on the caller's shell
resolution (the issue #294 shebang makes POSIX direct exec work, but on
Windows the extension dispatch can still hit the Store ``python`` stub);
a bare ``python`` token has the same hazard. The interpreter rendered is the
one the store process itself ran under, and the script path is resolved from
this file's location so the command is runnable from any working directory.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

STORE_PY = str(Path(__file__).resolve().parents[1] / "store.py")
_CMD_BARE = re.compile(r"^[A-Za-z0-9_\-.:\\/]+$")
_CMD_UNSAFE = frozenset("%!^\"")


def shell_token(value: str, shell: str) -> str:
    """Render one argv token for POSIX, cmd, PowerShell, or both-shell use."""
    value = str(value)
    if shell == "posix":
        return shlex.quote(value)
    if shell == "powershell":
        # PowerShell recognizes typographic apostrophes as quote delimiters too.
        for quote in "'\u2018\u2019\u201a\u201b":
            value = value.replace(quote, quote + quote)
        return "'" + value + "'"
    if shell in ("cmd", "both"):
        if _CMD_BARE.fullmatch(value):
            return value
        # The Windows argv parser consumes backslashes before a closing quote.
        trailing_slashes = len(value) - len(value.rstrip("\\"))
        return '"' + value.replace('"', '""') + "\\" * trailing_slashes + '"'
    raise ValueError("unknown operator command shell: %s" % shell)


def _cmd_token_supported(value: str) -> bool:
    return all(" " <= char <= "~" and char not in _CMD_UNSAFE for char in value)


def _cmd_command(tokens: list[str]) -> str:
    return " ".join(shell_token(token, "cmd") for token in tokens)


def _powershell_command(tokens: list[str]) -> str:
    return "& " + " ".join(shell_token(token, "powershell")
                             for token in tokens)


def render_command(tokens: list[str], *, shell: str | None = None) -> dict[str, str]:
    """Render an argv vector for the operator's POSIX or Windows shells.

    The shared ``action`` form remains usable in both Windows shells when the
    executable can be invoked without PowerShell's call operator. Shell choice
    is based only on the host running this renderer, never environment probes.
    """
    values = [str(token) for token in tokens]
    if not values:
        raise ValueError("operator command must contain an executable")
    if os.name != "nt":
        action = " ".join(shell_token(token, "posix") for token in values)
        return {"action": action, "action_cmd": "",
                "action_powershell": _powershell_command(values),
                "shell": "posix"}

    cmd_supported = all(_cmd_token_supported(value) for value in values)
    if shell == "cmd" and not cmd_supported:
        return {"action": _powershell_command(values), "action_cmd": "",
                "action_powershell": _powershell_command(values),
                "shell": "PowerShell"}
    action_cmd = _cmd_command(values) if cmd_supported else ""
    action_powershell = _powershell_command(values)
    # PowerShell accepts a bare executable path followed by quoted arguments;
    # a quoted executable requires &, which cmd.exe cannot parse.
    both_supported = (cmd_supported and bool(_CMD_BARE.fullmatch(values[0]))
                      and all(not any(char in value for char in "$`")
                              and not value.endswith("\\")
                              for value in values[1:]))
    if both_supported:
        action, label = action_cmd, "both"
    else:
        action, label = action_powershell, "PowerShell"
    return {"action": action, "action_cmd": action_cmd,
            "action_powershell": action_powershell, "shell": label}


def command_prefix() -> str:
    """Return a string prefix for existing schema and doctor callers."""
    return (shell_token(sys.executable, "posix") + " "
            + shell_token(STORE_PY, "posix"))
