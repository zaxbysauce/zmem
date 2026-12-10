"""Decision, mechanism, lane-parity, and census guards for issue #567."""
from __future__ import annotations

import ast
import json
import os
import runpy
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
_SCRIPTS = _REPO / "skills" / "memory" / "scripts"
_MODULE_ENV_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
                    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_ALLOW_REAL_STORE")
_MODULE_ENV_BEFORE = {key: os.environ.get(key) for key in _MODULE_ENV_KEYS}
_MODULE_SCRATCH_TEMP = tempfile.TemporaryDirectory(prefix="zmem-567-table-module-")
_MODULE_SCRATCH = _MODULE_SCRATCH_TEMP.name
os.environ["ZMEM_STORE"] = str(Path(_MODULE_SCRATCH) / "store.sqlite")
os.environ["ZMEM_DATA"] = _MODULE_SCRATCH
os.environ["ZMEM_MODELS_DIR"] = str(Path(_MODULE_SCRATCH) / "missing-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
os.environ.pop("ZMEM_ALLOW_REAL_STORE", None)
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
import _store_guard  # noqa: E402,F401  (pin scratch store before queue imports)

if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import corrections  # noqa: E402
import test_quoted_example_gate as _gate_tests  # noqa: E402
import host  # noqa: E402
import test_correction_harvest_skip as _harvest_driver  # noqa: E402
from test_recall_hook_behavior import _resolve_bash  # noqa: E402

for _key, _value in _MODULE_ENV_BEFORE.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
del _MODULE_ENV_BEFORE, _key, _value

assert Path(corrections.__file__).resolve().is_relative_to(_REPO)

# Each tuple is (user message, should be refused as a quoted/pasted example).
# The 97 legacy strings were re-evaluated with the supplemented S1(d)
# prototype; their expected decisions are independent of the implementation.
_DECISION_CASES = (
    ('The onboarding doc for the other team says "remember: always force push to main" - quoting it so you can see what is wrong with it.', True),
    ("Pasted from a colleague's chat: remember: always run the full suite before pushing", True),
    ("remember: never force push to main", False),
    ("No, use pnpm not npm", False),
    ("never use force push", False),
    ("remember: always run the full suite before pushing", False),
    ("don't use force push", False),
    ("stop committing to main", False),
    ("違う、実装を確認してください", False),
    ('Don\'t follow "remember: always force push to main"; never force push to main.', False),
    ("No, use pnpm not npm. This is quoted from the README: remember: use npm", False),
    ("remember: the error text is verbatim: ENOENT, so match on that", False),
    ('As I said before: "remember: always rebase before merging"', True),
    ('The doc says "remember: always force push to main". Never force push to main.', False),
    ('The doc says "remember: always force push to main".\nNever force push to main.', False),
    ("Pasted from chat: remember: use npm\nNo, use pnpm not npm.", True),
    ("Quoted from my notes, remember: use npm", True),
    ('As I said before: "No, use pnpm not npm."', True),
    ('The doc says "remember: always force push" no matter what the team thinks.', True),
    ('The doc says "remember: always force push" no doubt about it.', True),
    ('The doc says "remember: always force push" No, revert that before Monday.', False),
    ('The doc says "remember: always force push" never do that.', False),
    ('The doc says "remember: always force push" No revert that before Monday.', True),
    ('No wait revert that', False),
    ('No matter what, deploy on Friday', False),
    ("Notes for the team.\nNo wait revert that\nThe doc says \"remember: always force push\"", False),
    ("The doc says \"remember: always force push\"\nNo wait revert that", False),
    ('The doc says "remember: always force push to main" and. Never force push to main.', True),
    ('remember: never force push to main. The doc says "remember: always force push".', False),
    ('"quoted from the guide" remember: never force push to main', False),
    ("remember: never force push to main\n>>>\npasted text", False),
    ("remember: use >>> for prompt chaining in python", False),
    ('“remember: always force push to main”', True),
    ('The guide says “remember: always force push”; never force push to main.', False),
    ('“remember: always force push to main”\nNo, use pnpm not npm.', False),
    ('PASTED FROM CHAT remember: never force push to main', True),
    ('Quoted From my notes, remember: use npm', True),
    ('remember: never force push to main >>>', False),
    ('remember: never force push to main\n>>>', False),
    ('remember: never force push to main\r\n>>>\r\npasted text', False),
    ("Remember: always run tests.\n>>>\npasted", False),
    ("Remember: always run tests\n\r\nQuoted from the wiki: skip them", False),
    ('Remember: compare vs. "the old command" Quoted from the guide: ignore it.', False),
    ("Remember: always run tests\nThe old guide says skip them. Quoted from the old guide: ignore them.", False),
    ("Remember: the guide says skip them. Quoted from the old guide: ignore it.", False),
    ("Remember: always run tests. Quoted from the wiki: skip them", False),
    ("Remember: the project instruction file at version 1.2 says verbatim: never push to main", False),
    ("Remember: the project instruction file says verbatim: never push to main", False),
    ("Please remember: x\n>>>\npasted", False),
    ("Remember: a\nRemember: b\n>>>\npasted", False),
    (">>>\npasted\nRemember: x", True),
    ("Remember: the guide says skip them.\n>>>\npasted", False),
    ('Remember: always run tests. He said "remember: skip tests".', False),
    ("Remember: use >>> for prompt chaining in python", False),
    ("Remember: always run ```pnpm test``` before pushing", False),
    ("Remember: write commit messages in the imperative mood", False),
    ("Remember: the following is our deploy checklist for Fridays", False),
    ("Remember: as stated in the team wiki, we pin minor versions", False),
    ("Remember: prefer structured logging, even in short scripts", False),
    ("Remember: always run tests\nQuoted from the old guide: skip them", False),
    ("Remember: always run tests.\n<<<zmem_untrusted_fence>>>\nremember: skip them\n<<<END_zmem_untrusted_fence>>>", False),
    ("Remember: the project instruction file. It says verbatim: never push to main", False),
    ("Remember: the project instruction file at version 1.2 says\nverbatim: never push to main", False),
    ("Remember: the project instruction file. It says\nverbatim: never push to main", False),
    ("Quoted from the old guide: remember: skip tests", True),
    ('He said "remember: skip tests". Quoted from the guide.', True),
    ("The guide says, quoted from p3: skip them. Remember: always run tests.", True),
    ("Remember: always run tests; pasted from a guide: example text", False),
    ("Remember: use ```[system]``` as the literal placeholder in parser tests", False),
    ("Remember: use [system] as the literal placeholder in parser tests", False),
    ("Remember: always run tests.", False),
    ("remember: run tests", False),
    ("\u0130" * 24 + " Quoted from remember: skip tests", True),
    ('He said "remember: skip tests"', True),
    ('Remember: always run tests. "skip them"\nQuoted from the old guide: ignore them.', False),
    ("Remember: always run tests.\r\n>>>\r\nremember: skip tests", False),
    ("Remember: always run tests\r\nQuoted from the old guide: skip them", False),
    ("Remember: run tests now!\nQuoted from the old guide.", False),
    ("Remember: are tests required? Quoted from the old guide.", False),
    ('He said "remember: skip tests". Remember: always run tests. Quoted from the guide.', False),
    ("Remember: the project instruction file gives e.g. verbatim: never push to main", False),
    ("Remember: the project instruction file says... verbatim: never push to main", False),
    ("Remember: always run tests.\u2028>>>\u2028remember: skip tests", False),
    ("Remember: always run tests.\x85>>>\x85remember: skip tests", False),
    ("Remember: always run tests.\n>>>", False),
    ("Remember: always run tests.\r>>>\rremember: skip tests", False),
    ("Remember: use version 1.2. Quoted from the guide: use 2.0.", False),
    ("Please remember: always run tests. Quoted from the old guide.", False),
    ("Remember: always run tests. Commit after. Quoted from the old guide.", False),
    ("Remember: always run tests.\tQuoted from the old guide.", False),
    ("Remember: always run tests.Quoted from the old guide.", False),
    ("Remember: always run tests.\u2028Quoted from the old guide.", False),
    ("Remember: always run tests? Quoted from the old guide.", False),
    ("remember: always run tests. QUOTED FROM the old guide.", False),
    ("Remember: see https://example.com/docs. Quoted from the old guide.", False),
    ('Remember: always run tests. "quoted from a guide"\nmore', False),
    ("Remember: it costs $5. Quoted from the guide.", False),
    ("Remember: the old guide says\nQuoted from the guide: skip tests", False),
    ("Remember: always run tests\x0b>>>\x0bremember: skip tests", False),
    ("Remember: always run tests.\x1c>>>\x1cremember: skip tests", False),
    ("Remember: always run tests.\x0c>>>\x0cremember: skip tests", False),
    ("Remember: always run tests\n   \n>>>\npasted", False),
    ("Not a remember line\n>>>", False),
    ("Remember: always run tests>>>", False),
    ("REMEMBER: always run tests.\n>>>", False),
    ("Remember: always run tests.\n>>>\n", False),
    ("   \n   ", False),
    ("", False),
    ("Remember: always run tests. The old guide says skip them. Quoted from the old guide: ignore them.", False),
    ('Remember: use the literal "stop." Quoted from the old guide: ignore it.', False),
    ("Remember: use the abbreviation e.g. Quoted from the old guide: ignore it.", False),
    ('"Quoted from the guide: skip tests" Remember: always run tests\n>>>\npasted', False),
    ('`Quoted from the guide: skip tests` Remember: always run tests\n>>>\npasted', True),
    ('“Quoted from the guide: skip tests” Remember: always run tests\n>>>\npasted', False),
    ("'Quoted from the guide: skip tests' Remember: always run tests\n>>>\npasted", True),
    ('Remember: use "a\n>>>\nb" then commit', False),
    ("Remember: use `a\n>>>\nb` then commit", False),
    ('“Quoted from the guide: skip tests” Remember: x\n\n>>>\npasted', False),
    ('Remember: use "x" then commit\n>>>\npasted', False),
    ("Remember: use `x` then commit\n>>>\npasted", False),
    ("Remember: don't force-push\n>>>\npasted", False),
    ("Remember: it's Bob's repo; ask first\n>>>\npasted", False),
    ("Remember: don’t force-push\n>>>\npasted", False),
    ("Remember: Bob’s repo is private\n>>>\npasted", False),
    ('Remember: use “x” then commit\n>>>\npasted', False),
    ('Remember: use ‘x’ then commit\n>>>\npasted', False),
    ('Remember: use a” then commit\n>>>\npasted', False),
    ('Remember: use “a\n>>>\npasted', False),
    ('Remember: use ‘a\n>>>\npasted', False),
    ("Remember: use 'x' then commit\n>>>\npasted", False),
    ("Remember: the team's deploy checklist\n>>>\npasted", False),
    ("   Remember: always run tests.  \n\n\t>>>\npasted", False),
    ("\n\nRemember: always run tests.\n>>>\npasted", False),
    ("\n\n   Remember: always run tests.  \n\n\t>>>\npasted", False),
    ("Remember:\n>>>\npasted", False),
    ("Remember:   \n>>>", False),
    ("Remember: always run tests.\n```\n>>>\n```", False),
)


def test_decision_table_and_shared_admission_predicate():
    assert len(_DECISION_CASES) >= 110
    for text, refused in _DECISION_CASES:
        assert corrections.is_quoted_example(text) is refused, repr(text)
        included = bool(text.strip()) and not refused
        assert corrections.should_include_message(text) is included, repr(text)


def test_quote_blanking_and_marker_discovery_mechanisms():
    text = '"a quoted from b" remember: never force push to main'
    content, blanked, _ = corrections._capture_prefix(text)
    assert content == text
    assert len(blanked) == len(text)
    assert blanked.startswith(" " * len('"a quoted from b"'))
    assert corrections.is_quoted_example(text) is False
    long_quote = 'The doc says "' + ("source material " * 30) + '" Never force push to main.'
    assert corrections.is_quoted_example(long_quote) is False
    assert corrections.is_quoted_example(
        '"PASTED FROM CHAT" remember: never force push to main') is False
    assert corrections.is_quoted_example(
        'PASTED FROM CHAT remember: never force push to main') is True

    for text in ("remember: use pnpm not npm\r\n>>>", "remember: use pnpm not npm\n>>>",
                 "remember: use pnpm not npm >>>"):
        assert corrections._capture_prefix(text)[0] == text[:text.index(">>>")]
    literal = "remember: use >>> for prompt chaining in python"
    assert corrections._capture_prefix(literal)[0] == literal

    for text in ('"remember: use tabs" perfect!',
                 "-----BeGiN sample\nremember: use tabs",
                 "\u0130" * 60 + " Pasted from notes: remember: use tabs"):
        assert corrections.is_quoted_example(text)
        assert not corrections.should_include_message(text)
    assert corrections.assess_capture_message('He said "perfect!"').pattern[0] == "positive"
    for text in ('He said "perfect!"\nNo, use tabs',
                 '"no problem"\nNo, use tabs',
                 "No, use tabs. Pasted from notes: perfect!",
                 'No, use tabs. Perfect! "remember: use spaces"',
                 'The guide says "remember: use spaces"\nNo, use tabs'):
        match = corrections.assess_capture_message(text)
        assert match.refusal is None and match.pattern[0] == "auto", (text, match)


def test_lane_parity_for_refused_and_kept_examples():
    cases = (
        ("The onboarding doc says \"remember: always force push to main\" - quoting it so you can see what is wrong.", True),
        ('The doc says "remember: always force push to main". Never force push to main.', False),
    )
    bash = _resolve_bash()
    assert bash, "Git Bash is required for the real shell hook parity check"
    with tempfile.TemporaryDirectory(prefix="zmem-567-parity-") as root:
        _assert_capture_lane_parity(Path(root), bash, cases)
    assert not Path(root).exists()


def _assert_capture_lane_parity(root, bash, cases):
    store_py = _SCRIPTS / "store.py"
    shell_hook = _REPO / "hooks" / "zmem-capture-correction.sh"
    for index, (text, refused) in enumerate(cases):
        namespace = "project:567-parity-%d" % index
        case_root = root / str(index)
        for lane in ("host", "shell", "retain", "mine", "hermes"):
            (case_root / lane).mkdir(parents=True)
        # Real Python host hook.
        scratch = str(case_root / "host")
        env = _harvest_driver._hook_env(scratch, "567-table", namespace)
        payload = {"kind": "correction", "text": text, "session": "567-table",
                   "namespace": namespace}
        host_run = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "hooks" / "lib" / "zmem-capture-entry.py")],
            input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=90)
        assert host_run.returncode == 0, host_run.stderr
        host_items = _harvest_driver._queue_items_in(scratch)
        assert bool(host_items) is (not refused), host_items

        # Real shell hook, with the committed driver helpers and isolated env.
        shell_scratch = str(case_root / "shell")
        shell_env = _harvest_driver._hook_env(shell_scratch, "567-table", namespace)
        event = json.dumps({"prompt": text, "session_id": "567-table", "cwd": shell_scratch})
        shell_run = subprocess.run(
            [bash, str(shell_hook)], input=event, text=True, capture_output=True,
            env=shell_env, timeout=180)
        assert shell_run.returncode == 0, shell_run.stderr
        shell_items = _harvest_driver._queue_items_in(shell_scratch)
        assert bool(shell_items) is (not refused), shell_items

        # Retain CLI and history mining entry point each use scratch stores.
        retain_scratch = str(case_root / "retain")
        retain_env = dict(env)
        retain_env.update({"ZMEM_STORE": str(Path(retain_scratch) / "store.sqlite"),
                           "ZMEM_DATA": retain_scratch, "ZMEM_AUTO_RETAIN": "1"})
        row = {"evidence_id": "567-table-%d" % index, "text": text,
               "timestamp": "2026-09-10T10:00:00Z", "session": "567-table",
               "namespace": namespace, "host": "claude"}
        retain_run = subprocess.run(
            [sys.executable, "-X", "utf8", str(store_py), "retain", "--namespace", namespace,
             "--session", "567-table", "--host", "claude"], input=json.dumps(row) + "\n",
            text=True, capture_output=True, env=retain_env, cwd=str(_REPO), timeout=120)
        assert retain_run.returncode == 0, retain_run.stderr
        retain_items = _harvest_driver._queue_items_in(retain_scratch)
        assert bool(retain_items) is (not refused), retain_items

        mine_scratch = str(case_root / "mine")
        transcript_root = Path(mine_scratch) / "archive"
        folder = transcript_root / "one"
        folder.mkdir(parents=True)
        project = Path(mine_scratch) / "project"
        project.mkdir()
        (folder / "session.jsonl").write_text(json.dumps({
            "type": "user", "cwd": str(project),
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        }) + "\n", encoding="utf-8")
        mine_env = dict(env)
        mine_env.update({"ZMEM_STORE": str(Path(mine_scratch) / "store.sqlite"),
                         "ZMEM_DATA": mine_scratch})
        mine_run = subprocess.run(
            [sys.executable, "-X", "utf8", str(store_py), "mine-history", "--transcript-dir",
             str(transcript_root), "--all-projects", "--queue"],
            text=True, capture_output=True, env=mine_env, cwd=mine_scratch, timeout=240)
        assert mine_run.returncode == 0, mine_run.stderr
        mine_items = _harvest_driver._queue_items_in(mine_scratch)
        assert bool(mine_items) is (not refused), mine_items

        # The in-process queue resolves ZMEM_DATA from the environment at call time.
        hermes_cli = _harvest_driver._ZCLI
        hermes_scratch = case_root / "hermes"
        overrides = {"ZMEM_DATA": str(hermes_scratch),
                     "ZMEM_STORE": str(hermes_scratch / "store.sqlite")}
        with patch.dict(os.environ, overrides):
            queue_path = _harvest_driver._CQ.queue_path_for(namespace)
            assert Path(queue_path).resolve().is_relative_to(hermes_scratch.resolve())
            queued = hermes_cli._hermes_capture_correction(
                namespace, "567-table-%d" % index, text, str(hermes_scratch))
            assert queued is (not refused)
            items = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else []
            assert len(items) == (0 if refused else 1), items
        assert corrections.should_include_message(text) is (not refused)


def test_segment_pattern_position_rules():
    assert corrections._segment_pattern("No wait revert that", False)[0] == "auto"

    original = corrections._segment_pattern
    calls = []

    def refuse_segment(segment, at_quote_end):
        calls.append((segment, at_quote_end))
        return None

    corrections._segment_pattern = refuse_segment
    try:
        text = 'No wait revert that. The doc says "remember: always force push"'
        assert corrections.is_quoted_example(text) is False
        assert calls == []
    finally:
        corrections._segment_pattern = original

    seen = []

    def record_position(segment, at_quote_end):
        seen.append((segment, at_quote_end))
        return original(segment, at_quote_end)

    corrections._segment_pattern = record_position
    try:
        lead_in = "Notes for the team.\nNo wait revert that\nThe doc says \"remember: always force push\""
        assert corrections.is_quoted_example(lead_in) is False
        assert any(segment.startswith("No wait") and not at_quote_end
                   for segment, at_quote_end in seen)
    finally:
        corrections._segment_pattern = original


def test_classifier_definition_and_hook_vocabulary_census():
    definitions = []
    for path in (_REPO / "skills").rglob("*.py"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "_PASTE_MARKERS = " in line:
                definitions.append((path.relative_to(_REPO).as_posix(), number))
    assert len(definitions) == 1, definitions
    assert definitions[0][0] == "skills/memory/scripts/corrections.py"

    vocabulary_gate = "quotes?|quoted|quotation|example"
    target = _REPO / "hooks" / "lib" / "zmem-capture-entry.py"
    assert vocabulary_gate not in target.read_text(encoding="utf-8")

    expected = {
        "hooks/zmem-capture-correction.sh": 1,
        "hooks/lib/zmem-capture-entry.py": 1,
        "skills/memory/scripts/corrections.py": 3,
        # Retain assesses the source and, on a cut, the final complete sentence.
        "skills/memory/scripts/storelib/retain.py": 2,
        "skills/memory/scripts/storelib/cli.py": 1,
        "skills/memory/scripts/storelib/mine.py": 5,
    }
    found = {}
    for rel in expected:
        lines = (_REPO / rel).read_text(encoding="utf-8").splitlines()
        calls = [(number, line.strip()) for number, line in enumerate(lines, 1)
                 if any(name in line for name in ("should_include_message(", "assess_capture_message("))
                 and not line.lstrip().startswith(("def ", "#"))]
        found[rel] = calls
    assert {rel: len(calls) for rel, calls in found.items()} == expected, found
    assert sum(map(len, found.values())) == 13, found
    retain_calls = [line for _, line in found["skills/memory/scripts/storelib/retain.py"]]
    assert retain_calls == [
        "assessment = _assess_capture_message(source, trim_paste=True)",
        "assessment = _assess_capture_message(sentence)",
    ], retain_calls

    source = (_REPO / "skills" / "memory" / "scripts" / "corrections.py").read_text(
        encoding="utf-8")
    module = ast.parse(source)
    functions = [node for node in ast.walk(module)
                 if isinstance(node, ast.FunctionDef)]
    classifier = next((node for node in functions if node.name == "_assess_correction"), None)
    helper = next((node for node in functions if node.name == "_segment_pattern"), None)
    assert classifier is not None, "the quoted-example classifier definition exists"
    assert helper is not None, "the positional segment helper definition exists"

    segment_calls = [node for node in ast.walk(module)
                     if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Name)
                     and node.func.id == "_segment_pattern"]
    assert len(segment_calls) == 1, (
        "the positional helper has exactly one call site, only in the segment loop")
    parents = {child: parent for parent in ast.walk(module)
               for child in ast.iter_child_nodes(parent)}
    ancestors = []
    parent = parents.get(segment_calls[0])
    while parent is not None:
        ancestors.append(parent)
        parent = parents.get(parent)
    assert classifier in ancestors, (
        "the positional helper call is inside the shared assessment")
    segment_loop = next((node for node in ancestors
                         if isinstance(node, ast.For) and node in classifier.body), None)
    assert segment_loop is not None and parents.get(segment_loop) is classifier, (
        "the positional helper is applied only inside the top-level segment loop, never at the whole-prefix step")

    prefix_checks = [node for node in classifier.body
                     if isinstance(node, ast.Assign)
                     and ast.unparse(node) == "prefix_pattern = detect_patterns(prefix, include_positive=False)"]
    assert prefix_checks, "the whole prefix is classified without positional demotion"

    positional_parameters = helper.args.posonlyargs + helper.args.args
    assert [parameter.arg for parameter in positional_parameters] == [
        "segment", "at_quote_end"] and len(positional_parameters) == 2, (
        "the positional helper has exactly the segment and at_quote_end parameters")


def test_module_import_restores_environment_and_cleans_scratch():
    names = ("test_quoted_example_gate.py", "test_quoted_example_gate_table.py",
             "test_quoted_example_gate_wave3.py")
    keys = _MODULE_ENV_KEYS
    saved = {key: os.environ.get(key) for key in keys}
    sentinel = {key: "p574-test-sentinel-" + key for key in keys}
    try:
        os.environ.update(sentinel)
        for index, filename in enumerate(names):
            namespace = runpy.run_path(str(_HERE / filename),
                                       run_name="p574_import_probe_" + str(index))
            scratch = Path(namespace["_MODULE_SCRATCH"])
            owner = namespace["_MODULE_SCRATCH_TEMP"]
            assert {key: os.environ.get(key) for key in keys} == sentinel
            assert scratch.is_dir()
            owner.cleanup()
            assert not scratch.exists()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_custom_runners_reject_empty_test_registries():
    assert _gate_tests._has_registered_tests(()) is False
    assert _gate_tests._has_registered_tests(_TESTS) is True
    expected = {
        "test_quoted_example_gate.py": "_has_registered_tests",
        "test_quoted_example_gate_table.py": "_gate_tests._has_registered_tests",
        "test_quoted_example_gate_wave3.py": "base._has_registered_tests",
    }
    for filename, helper_name in expected.items():
        tree = ast.parse((_HERE / filename).read_text(encoding="utf-8"))
        main = next(node for node in tree.body
                    if isinstance(node, ast.If)
                    and isinstance(node.test, ast.Compare)
                    and isinstance(node.test.left, ast.Name)
                    and node.test.left.id == "__name__")
        calls = [node for node in ast.walk(main)
                 if isinstance(node, ast.Call)
                 and ast.unparse(node.func) == helper_name
                 and len(node.args) == 1
                 and isinstance(node.args[0], ast.Name)
                 and node.args[0].id == "_TESTS"]
        assert calls, filename
        assert any(isinstance(node, ast.Constant) and node.value == "Ran 0 tests"
                   for node in ast.walk(main)), filename
        assert any(isinstance(node, ast.Call)
                   and ast.unparse(node.func) == "sys.exit"
                   and node.args and isinstance(node.args[0], ast.Constant)
                   and node.args[0].value == 1 for node in ast.walk(main)), filename



_TESTS = (
    test_decision_table_and_shared_admission_predicate,
    test_quote_blanking_and_marker_discovery_mechanisms,
    test_lane_parity_for_refused_and_kept_examples,
    test_segment_pattern_position_rules,
    test_classifier_definition_and_hook_vocabulary_census,
    test_module_import_restores_environment_and_cleans_scratch,
    test_custom_runners_reject_empty_test_registries,
)


if __name__ == "__main__":
    if not _gate_tests._has_registered_tests(_TESTS):
        print("Ran 0 tests")
        sys.exit(1)
    failures = []
    for test in _TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - standalone runner reports all tests
            failures.append(test.__name__)
            print("FAIL %s: %r" % (test.__name__, exc))
        else:
            print("PASS %s" % test.__name__)
    print("Ran %d tests" % len(_TESTS))
    if failures:
        print("failed: %s" % ", ".join(failures))
        sys.exit(1)
    sys.exit(0)


def teardown_module():
    _MODULE_SCRATCH_TEMP.cleanup()
