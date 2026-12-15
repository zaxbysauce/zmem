"""Keep the compact memory entry point and active CLI examples coherent."""
from __future__ import annotations

import ast
import importlib.util
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "memory" / "SKILL.md"
REFERENCES = SKILL.parent / "references"
CLI_REFERENCE = REFERENCES / "cli-reference.md"
HISTORICAL_OVERLAY = REFERENCES / "historical-overlay.md"
FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
FLAG_RE = re.compile(r"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]*)")
INVOCATION_RE = re.compile(
    r"^\s*<interpreter>\s+<(?P<script>store|doctor)\.py>\s+(?P<args>.+?)\s*$"
)
STORE_CLI = SKILL.parent / "scripts" / "storelib" / "cli.py"
DOCTOR_CLI = SKILL.parent / "scripts" / "doctor.py"
# AST-only contract test: source is read as text and parsed; no store is opened.
#244-census-exempt


def _literal_long_options(tree: ast.AST, parser_name: str) -> set[str]:
    """Collect literal long options attached to one argparse parser variable."""
    options: set[str] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == parser_name
        ):
            continue
        for argument in node.args:
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                if argument.value.startswith("--"):
                    options.add(argument.value)
    return options


def _parser_long_options(tree: ast.AST, parser_name: str) -> set[str]:
    """Collect literal options added directly or by shared helpers in its scope."""
    options = _literal_long_options(tree, parser_name)
    helper_name = "_add_response_budget_options"
    if any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == helper_name
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == parser_name
        for node in ast.walk(tree)
    ):
        helper = next(
            (node for node in ast.walk(tree)
             if isinstance(node, ast.FunctionDef) and node.name == helper_name),
            None,
        )
        if helper is None or not helper.args.args:
            raise AssertionError(f"{helper_name} must declare a parser argument")
        options |= _literal_long_options(helper, helper.args.args[0].arg)
    return options


def _store_long_options(subcommand: str, owner: str | None = None) -> set[str]:
    """Options on an individual store subparser and its shared parent flags."""
    tree = ast.parse(STORE_CLI.read_text(encoding="utf-8"), filename=str(STORE_CLI))
    parser_name: str | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        direct = isinstance(call.func, ast.Name) and call.func.id == "_add_parser"
        nested = (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "add_parser"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == owner
        )
        if not (
            (nested if owner else direct)
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and call.args[0].value == subcommand
        ):
            continue
        parser_name = next(
            (target.id for target in node.targets if isinstance(target, ast.Name)), None
        )
        if parser_name:
            break
    if parser_name is None:
        raise AssertionError(f"store.py {subcommand} parser declaration was not found")
    return (
        {"--help"}
        | _parser_long_options(tree, parser_name)
        | _literal_long_options(tree, "_auto_rekey_parent")
    )


def _doctor_long_options() -> set[str]:
    """Options on the standalone doctor parser."""
    tree = ast.parse(DOCTOR_CLI.read_text(encoding="utf-8"), filename=str(DOCTOR_CLI))
    return {"--help"} | _literal_long_options(tree, "ap")


def _documented_invocations() -> dict[str, list[set[str]]]:
    """Map each active example to the actual entrypoint/subcommand it calls."""
    text = CLI_REFERENCE.read_text(encoding="utf-8")
    result: dict[str, list[set[str]]] = {
        "store.py recall": [], "store.py add": [], "store.py embedding-health": [],
        "doctor.py": [], "store.py capture-backlog status": [],
        "store.py capture-backlog replay": [],
        "store.py capture-backlog retry": [],
        "store.py capture-backlog discard-stranded": [],
    }
    for block in FENCE_RE.findall(text):
        for line in block.splitlines():
            invocation = INVOCATION_RE.match(line)
            if invocation is None:
                continue
            script = invocation.group("script")
            args = invocation.group("args")
            if script == "store":
                tokens = args.split()
                depth = 2 if tokens and tokens[0] == "capture-backlog" else 1
                owner = "store.py " + " ".join(tokens[:depth])
                if owner not in result:
                    raise AssertionError("documented store.py example must name its subcommand")
                result[owner].append(set(FLAG_RE.findall(args)))
            else:
                result["doctor.py"].append(set(FLAG_RE.findall(args)))
    return result


class MemorySkillContractTests(unittest.TestCase):
    def test_front_door_stays_compact_and_links_existing_references(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertLess(
            len(text.splitlines()),
            500,
            "SKILL.md is the short entry point; keep detailed guidance in references",
        )
        self.assertTrue(CLI_REFERENCE.is_file())
        self.assertTrue(HISTORICAL_OVERLAY.is_file())
        self.assertIn("references/cli-reference.md", text)
        self.assertIn("references/historical-overlay.md", text)
        for required_front_door_contract in (
            "## Choose the workflow",
            "## Safety and data handling",
            "## Schema 16 and forward compatibility",
            "UPGRADE-REQUIRED",
            "Back up the",
            "verified Codex hook",
            "unsupported ZCode SubagentStart",
        ):
            self.assertIn(required_front_door_contract, text)

    def test_schema_16_contract_remains_in_the_front_door(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        spec = importlib.util.spec_from_file_location(
            "zmem_schema_meta", SKILL.parent / "scripts" / "schema_meta.py"
        )
        assert spec is not None and spec.loader is not None
        schema_meta = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schema_meta)
        self.assertIn("Schema 16", text)
        self.assertIn("UPGRADE-REQUIRED", text)
        self.assertIn("entity kinds v2", text)
        for kind in (
            "person", "project", "tool", "preference", "host", "service",
            "model", "repo", "file", "command", "error_class", "other",
        ):
            self.assertIn(f"`{kind}`", text)
        self.assertIn("ZMEM_ALLOW_NEWER_SCHEMA=1", text)
        self.assertRegex(text, r"`entity_card`[^.]{0,160}?REJECT")
        self.assertIn("FORWARD_COMPAT_SCHEMA_VERSION", text)
        self.assertIn(
            f"forward ceiling is {schema_meta.FORWARD_COMPAT_SCHEMA_VERSION}", text
        )
        self.assertIn("Back up the store before enabling it", " ".join(text.split()))

    def test_active_cli_examples_use_argparse_options(self) -> None:
        examples = _documented_invocations()
        self.assertEqual(
            {owner for owner, invocations in examples.items() if invocations},
            set(examples),
            "document recall, embedding health, and doctor diagnostics",
        )
        expectations = {
            "store.py recall": {
                "--query", "--explain", "--target", "--as-of",
                "--min-confidence", "--include-global", "--global-limit",
            },
            "store.py add": {
                "--namespace", "--type", "--content", "--capture-mode",
                "--capture-op-id", "--json",
            },
            "store.py embedding-health": {"--json"},
            "store.py capture-backlog status": {"--json"},
            "store.py capture-backlog replay": {"--limit", "--json"},
            "store.py capture-backlog retry": {"--op-id"},
            "store.py capture-backlog discard-stranded": {"--op-id", "--confirm"},
            "doctor.py": {
                "--project", "--repo-root", "--format", "--miss-rate",
                "--store", "--miss-db", "--miss-limit",
            },
        }
        declared = {
            "store.py recall": _store_long_options("recall"),
            "store.py add": _store_long_options("add"),
            "store.py embedding-health": _store_long_options("embedding-health"),
            "doctor.py": _doctor_long_options(),
            **{f"store.py capture-backlog {name}": _store_long_options(name, "backlog_cmds")
               for name in ("status", "replay", "retry", "discard-stranded")},
        }
        for owner, invocations in examples.items():
            used = set().union(*invocations)
            self.assertTrue(expectations[owner] <= used, f"{owner} examples lack options")
            self.assertLessEqual(
                used,
                declared[owner],
                f"{owner} example has options absent from its owning argparse parser",
            )
        for invocation in examples["store.py recall"]:
            self.assertIn("--query", invocation, "each recall needs its required query")
        for invocation in examples["store.py add"]:
            self.assertTrue(
                expectations["store.py add"] <= invocation,
                "each automatic capture example needs its required add options",
            )
        for invocation in examples["doctor.py"]:
            if "--miss-rate" in invocation:
                self.assertIn(
                    "--store", invocation,
                    "miss-rate diagnostics must use an explicit snapshot store",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
