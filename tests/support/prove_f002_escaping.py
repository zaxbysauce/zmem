"""F-002: prove the restore path's echoes are escaped -- EXHAUSTIVELY.

This module is executed by the swarm probe RUNNER, so its receipt is
runner-originated and the tree it analyses is the REVIEWED REVISION's
(the runner extracts the revision and runs this module inside it; the
module finds the scripts tree relative to its own file, never through a
worktree path).

The analysis:

1. The restore path is DERIVED from the call graph inside the tree:
   `cmd_restore` in `storelib/backup.py`, walked across module
   boundaries. A call is resolved by the CALLING MODULE'S IMPORTS
   (precise); a call that cannot be resolved that way (an attribute
   call, a dynamically bound name) is resolved to EVERY module that
   defines that name -- an over-approximation, which is sound for a
   coverage claim. **No call target is ever dropped**, and the receipt
   says how many were ambiguous.

2. EVERY argument of EVERY print is checked: an f-string's interpolated
   values, a `%` format's arguments, a `.format()` call's arguments, and
   a PLAIN argument (which `print` renders unescaped). And the ARGUMENT
   of every `str`/`int`/`float` call is checked as strictly as a bare
   interpolated value.

3. The result is reported in TWO scopes, because they are different
   claims:
   - THE RESTORE PATH'S OWN OUTPUT -- the functions of
     `storelib/backup.py` that `cmd_restore` reaches. This is the scope
     F-002 names, and every rendered value in it must be escaped. A
     value here FAILS the test.
   - OTHER COMMANDS' OUTPUT, reachable from the restore path -- the rest
     of the transitive closure. These belong to other commands, and
     they are DISCLOSED here rather than hidden.

The one authorized exception is the manual-recovery command, whose path
must stay byte-exact (F-002's own exception, and the only one).

Byte-level write.
"""
from __future__ import annotations

import ast
import os
import sys
import unittest
from pathlib import Path

# the tree this module runs in: tests/support/<this file> -> the root
TREE = Path(__file__).resolve().parents[2]
SCRIPTS = TREE / "skills/memory/scripts"
ENTRY = "cmd_restore"
OWNER_MODULE = "backup.py"

# the authorized exception: the copy-paste recovery command
AUTHORIZED = ("roll back by hand with",)

# values that are safe unescaped, each with the reason it is safe
ALLOWED = {
    "_what": "a constant message (one of two literal strings)",
    "total": "an integer count",
    "live": "an integer count",
    "pre_info['snapshot_total']": "an integer count",
    "pre_info['snapshot_live']": "an integer count",
}


def load_modules():
    """Every module in the scripts tree, parsed."""
    modules = {}
    for path in sorted(SCRIPTS.rglob("*.py")):
        try:
            src = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
            modules[str(path)] = ast.parse(src)
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
    return modules


def module_functions(modules):
    """The functions, by (module path, name)."""
    funcs = {}
    for path, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs[(path, node.name)] = node
    return funcs


def module_imports(tree):
    """The names each module imports, and from where.

    `import X` binds the module X; `from X import a, b` binds a and b to
    X. This is how a call is resolved PRECISELY.
    """
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                names[bound] = alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                for alias in node.names:
                    bound = alias.asname or alias.name
                    names[bound] = node.module.split(".")[0]
    return names


def calls_in(node):
    out = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Name):
                out.add(fn.id)
            elif isinstance(fn, ast.Attribute):
                out.add(fn.attr)
    return out


def resolve(name, path, modules, funcs, imports):
    """Where a called name lives.

    Returns (targets, ambiguous). The resolution is an OVER-
    APPROXIMATION that never drops a target: EVERY module that defines
    the called name is a candidate, whether or not the calling module
    also defines it. (Python binds the same-module definition, but
    keeping the others is what makes the coverage claim mechanical: a
    same-name definition elsewhere cannot make the proof miss a call.)

    `ambiguous` is True when more than one module defines the name; the
    receipt counts those, so the reader can see the over-approximation
    rather than take it on trust.

    `imported` names the module the calling module imported the name
    from -- the precise binding, when there is one.
    """
    hits = sorted(k for k in funcs if k[1] == name)
    if not hits:
        return [], False, None
    imported = imports.get(name)
    precise = None
    if imported:
        candidates = [k for k in hits if Path(k[0]).stem == imported]
        if candidates:
            precise = candidates[0]
    return hits, len(hits) > 1, precise


def module_constants(tree):
    """The module-level constants: a name bound to a literal."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1                 and isinstance(node.targets[0], ast.Name)                 and isinstance(node.value, ast.Constant):
            out[node.targets[0].id] = node.value
    return out


def derived(expr, path):
    """Is this a DERIVED value? A literal, or a module-level CONSTANT,
    is not."""
    if isinstance(expr, ast.Constant):
        return False
    if path is not None and isinstance(expr, ast.Name)             and expr.id in CONSTANTS.get(path, {}):
        return False
    return True


def format_args(expr):
    """The values a `%`-format or a `.format()` renders.

    A `.format()` renders its POSITIONAL arguments AND its KEYWORD
    arguments' values, so both are returned.
    """
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mod):
        return [expr.right]
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "format"):
        return list(expr.args) + [kw.value for kw in expr.keywords]
    return None


def origin(func_node, expr):
    """The assignment that defines an excused value."""
    name = None
    if isinstance(expr, ast.Name):
        name = expr.id
    elif isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name):
        name = expr.value.id
    if name is None:
        return "(no single defining assignment)"
    for sub in ast.walk(func_node):
        targets = []
        if isinstance(sub, ast.Assign):
            targets, value = sub.targets, sub.value
        elif isinstance(sub, ast.AnnAssign):
            targets, value = [sub.target], sub.value
        else:
            continue
        for tgt in targets:
            if isinstance(tgt, ast.Name) and tgt.id == name:
                try:
                    return ast.unparse(value)[:200]
                except Exception:
                    return "(unparseable)"
    return "(no assignment to %s in this function)" % name


def check_value(expr, where, path=None):
    """Check one rendered value. Returns (problem, excused)."""
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        fname = expr.func.id
        if fname == "_esc":
            return None, None
        if fname in ("str", "int", "float"):
            if not expr.args:
                return None, None
            arg = expr.args[0]
            shown = ast.unparse(arg)[:60]
            if shown in ALLOWED:
                return None, (shown, ALLOWED[shown])
            if not derived(arg, path):
                return None, None
            return ("renders %s(%s) -- the call's ARGUMENT is a derived value "
                    "and is not escaped" % (fname, shown), None)
    fmt = format_args(expr)
    if fmt is not None:
        for arg in fmt:
            if not derived(arg, path):
                continue
            shown = ast.unparse(arg)[:60]
            if shown in ALLOWED:
                continue
            return ("renders %s -- a derived value that is not escaped"
                    % shown, None)
        return None, None
    if not derived(expr, path):
        return None, None
    shown = ast.unparse(expr)[:60]
    if shown in ALLOWED:
        return None, (shown, ALLOWED[shown])
    return ("renders %s -- a derived value that is not escaped" % shown, None)


def scan(scope, keys, modules):
    """Scan the functions in `keys`; returns (problems, disclosures,
    checked, excused)."""
    problems, disclosures, excused = [], [], []
    checked = 0
    for key in sorted(keys):
        path, name = key
        node = FUNCTIONS[key]
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            fn = sub.func
            if not (isinstance(fn, ast.Name) and fn.id == "print"):
                continue
            # `sep=` and `end=` are RENDERED by the print; `file=` is its
            # destination, not rendered text
            rendered = list(sub.args) + [kw.value for kw in sub.keywords
                                        if kw.arg in ("sep", "end")]
            for arg in rendered:
                where = "%s:%d" % (os.path.basename(path), sub.lineno)
                if isinstance(arg, ast.JoinedStr):
                    text = "".join(p.value for p in arg.values
                                   if isinstance(p, ast.Constant)
                                   and isinstance(p.value, str))
                    if any(tok in text for tok in AUTHORIZED):
                        continue
                    for part in arg.values:
                        if not isinstance(part, ast.FormattedValue):
                            continue
                        checked += 1
                        problem, exc = check_value(part.value, where, path)
                        if problem:
                            (problems if scope == "own"
                             else disclosures).append("%s %s"
                                                      % (where, problem))
                        elif exc:
                            excused.append((exc[0], exc[1],
                                            origin(node, part.value)))
                        # a nested format_spec renders its own values:
                        # f"{x:{width}}" renders `width`
                        spec = part.format_spec
                        if spec is not None:
                            for nested in spec.values:
                                if not isinstance(nested,
                                                  ast.FormattedValue):
                                    continue
                                checked += 1
                                nproblem, nexc = check_value(nested.value,
                                                             where, path)
                                if nproblem:
                                    (problems if scope == "own"
                                     else disclosures).append("%s %s"
                                                              % (where, nproblem))
                                elif nexc:
                                    excused.append((nexc[0], nexc[1],
                                                    origin(node, nested.value)))
                else:
                    if not derived(arg, path):
                        continue
                    checked += 1
                    problem, exc = check_value(arg, where, path)
                    if problem:
                        (problems if scope == "own"
                         else disclosures).append("%s %s" % (where, problem))
                    elif exc:
                        excused.append((exc[0], exc[1], origin(node, arg)))
    return problems, disclosures, checked, excused


MODULES = load_modules()
FUNCTIONS = module_functions(MODULES)
IMPORTS = {p: module_imports(t) for p, t in MODULES.items()}
CONSTANTS = {p: module_constants(t) for p, t in MODULES.items()}


def derive_restore_path():
    """The restore path, derived from `cmd_restore`."""
    root = None
    for (path, name) in FUNCTIONS:
        if name == ENTRY and Path(path).parent.name == "storelib" \
                and Path(path).stem == "backup":
            root = (path, name)
    if root is None:
        raise AssertionError("the entry point %s is not in backup.py" % ENTRY)
    reachable = {}
    ambiguous = set()
    precise_bindings = set()
    stack = [root]
    while stack:
        key = stack.pop()
        if key in reachable:
            continue
        reachable[key] = FUNCTIONS[key]
        for called in calls_in(FUNCTIONS[key]):
            targets, is_ambiguous, precise = resolve(
                called, key[0], MODULES, FUNCTIONS, IMPORTS[key[0]])
            if is_ambiguous:
                ambiguous.add((key[1], called))
            if precise is not None:
                precise_bindings.add((key[1], called))
            for target in targets:
                if target not in reachable:
                    stack.append(target)
    return reachable, ambiguous, precise_bindings, root


class RestoreOutputEscapingTest(unittest.TestCase):
    """The restore path's own output is fully escaped."""

    def test_the_restore_paths_own_output_is_escaped(self):
        reachable, ambiguous, precise_bindings, root = derive_restore_path()
        own = {k for k in reachable if Path(k[0]).name == OWNER_MODULE}
        others = {k: v for k, v in reachable.items() if k not in own}
        print("F002: the restore path, DERIVED from %s: %d functions in %d "
              "modules" % (ENTRY, len(reachable),
                           len({k[0] for k in reachable})))
        print("F002:   of those, %d are the restore path's OWN functions "
              "(%s)" % (len(own), OWNER_MODULE))
        print("F002:   %d called names are DEFINED IN MORE THAN ONE MODULE; "
              "each was resolved to EVERY module that defines it (an "
              "over-approximation, so no call target can be dropped): %s"
              % (len(ambiguous),
                 ", ".join(sorted("%s->%s" % a for a in ambiguous))[:400]))
        print("F002:   %d called names had a PRECISE binding through the "
              "calling module's imports; the rest were resolved by the "
              "over-approximation above"
              % len(precise_bindings))
        print("F002:   the module-level constants are recognised as constants")

        problems, _, own_checked, excused = scan("own", own, MODULES)
        _, disclosures, other_checked, _ = scan("other", others, MODULES)
        print("F002: THE RESTORE PATH'S OWN OUTPUT: %d rendered values "
              "checked, %d safe-but-unescaped (each listed with its reason "
              "and its definition), %d unescaped"
              % (own_checked, len(excused), len(problems)))
        for shown, why, org in excused:
            print("F002:   SAFE (not escaped): %s -- %s" % (shown, why))
            print("F002:       defined by: %s" % org)
        for p in problems:
            print("F002: UNESCAPED: %s" % p)
        print("F002: DISCLOSED -- other commands' output, reachable from the "
              "restore path but NOT the restore path's own output (%d "
              "rendered values checked, %d unescaped):"
              % (other_checked, len(disclosures)))
        for d in disclosures:
            print("F002:   disclosed: %s" % d)

        self.assertEqual(problems, [],
                         "the restore path's own output renders an unescaped "
                         "derived value: %r" % (problems,))
        self.assertGreater(own_checked, 0,
                           "the analysis checked nothing -- it is vacuous")


class CheckerCoverageTest(unittest.TestCase):
    """The checker must FLAG an unescaped derived value in every form it
    claims to cover.

    A checker that cannot demonstrate its own coverage is not evidence of
    coverage, so each form the proof claims to check gets one
    deliberately-unescaped value, and the checker must reject it.
    """

    def _flagged(self, source):
        """Does the REAL scan flag the unescaped value in this snippet?

        The synthetic function is registered in FUNCTIONS for the
        duration, so the production `scan()` -- where the nested-format
        handling lives -- is what runs.
        """
        import textwrap
        tree = ast.parse("def probe():\n"
                         + textwrap.indent(source, "    "))
        func = tree.body[0]
        key = ("<self>", func.name)
        FUNCTIONS[key] = func
        try:
            problems, _disclosures, checked, _excused = scan(
                "own", {key: func}, {})
        finally:
            FUNCTIONS.pop(key, None)
        return bool(problems), checked

    def test_a_keyword_argument_is_flagged(self):
        flagged, _checked = self._flagged(
            'print("{x}".format(x=derived))')
        self.assertTrue(flagged,
                        "a .format() KEYWORD argument is not checked")

    def test_a_positional_argument_is_flagged(self):
        flagged, _checked = self._flagged('print("{x}".format(derived))')
        self.assertTrue(flagged,
                        "a .format() positional argument is not checked")

    def test_a_nested_format_spec_is_flagged(self):
        # the OUTER value is ESCAPED, so the only unescaped value is the
        # nested one: if the nested handling were missing, NOTHING would
        # be flagged and this leg would fail
        flagged, checked = self._flagged('print(f"{_esc(x):{width}}")')
        self.assertTrue(flagged,
                        "an f-string's nested format_spec is not checked")
        self.assertGreaterEqual(checked, 2,
                                "the nested format_spec was not examined")

    def test_a_plain_argument_is_flagged(self):
        flagged, _checked = self._flagged("print(derived)")
        self.assertTrue(flagged,
                        "a plain print argument is not checked")

    def test_a_percent_format_is_flagged(self):
        flagged, _checked = self._flagged('print("%s" % derived)')
        self.assertTrue(flagged,
                        "a %-format argument is not checked")

    def test_an_escaped_value_is_not_flagged(self):
        flagged, _checked = self._flagged('print(_esc(derived))')
        self.assertFalse(flagged, "an escaped value is flagged")


if __name__ == "__main__":
    unittest.main()
