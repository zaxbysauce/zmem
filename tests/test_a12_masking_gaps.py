"""Issue #758: credential shapes that were not masked, or written before a refusal.

Text rules, the namespace check, auto-retain, the damaged-queue message,
queue-add, and the write tools of Hermes and OpenCode. The hub is a stand-in
that records each call. tests/test_a12_masker_parity.mjs compares the rules with
the two JavaScript maskers.

Run: python tests/test_a12_masking_gaps.py
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
RETAIN_DRIVER = REPO_ROOT / "hooks" / "lib" / "zmem-retain-process.py"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-758-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
import correction_queue  # noqa: E402
import redaction  # noqa: E402

MARK = "[REDACTED_SECRET]"
REFUSED = "namespace_secret_like"
# Every value is invented and put together at run time.
RUN = "a1B2c3D4e5"
HEX = "a1b2c3d4" * 8
WORD = "".join(("hunter", "2hunter", "2"))
GHP = "ghp_" + RUN * 4
AKIA = "AKIA" + "A1B2C3D4" * 2
JWT = "eyJ" + RUN * 4 + "." + "Z9y8X7w6V5"
BEGIN = "-----BEGIN RSA PRIVATE " + "KEY-----"
END = "-----END RSA PRIVATE " + "KEY-----"
ESC = "\x1b"
# Issue item 13: the start of the token and an invented body.
NEW_SHAPES = {
    "glpat-": RUN * 2,
    "npm_": (RUN * 4)[:36],
    "ASIA": "A1B2C3D4" * 2,
    "hf_": RUN * 3 + "a1B2",
    "sk_live_": RUN * 2 + "a1B2",
    "xapp-": "1-A1B2C3D4E5-1234567890123-" + RUN * 4,
    "SG.": (RUN * 3)[:22] + "." + (RUN * 5)[:43],
    "pypi-": RUN * 8,
    "dop_v1_": HEX,
    "shpat_": HEX[:32],
    "ya29.": RUN * 6,
    "ATATT3x": RUN * 6,
}
BASE = "project:github.com/acme/"
ORDINARY = [BASE + name for name in (
    "npm_scripts", "asia-pacific-site", "asiapacificdashboard", "hf_datasets",
    "ghp_import", "x_ghp_import", "glpat-helper", "pypi-server",
    "glpat-rotation-automation-service", "xapp-2-frontend-application",
    "dop_v1_migration", "shpat_docs", "ya29.archive", "sk_live_demo",
    "xapp-control-plane-service-one", "atatt3x-notes",
    "npm_scripts/" + HEX[:32], "ghp_import/" + HEX[:40],
    "sk-tools/some-long-repository-name-for-tests", "100%25-coverage",
    "tokens/repo", "deploy-token/repo", "tokenizers/" + HEX[:40],
    "hotkey/" + HEX[:40], "authors/" + HEX[:40],
    "auth/550e8400-e29b-41d4-a716-446655440000/frontend-service-notes",
    "auth/e2e-k8s-s3-oauth2-integration-tests-for-the-service",
    "auth/release-2026-01-15/python3-tools/deployment-guide-for-teams",
)] + ["project:sg.example-company.internal.example.com/team/repo"]


def _mask(text):
    return redaction.redact_secret_like_text(text)[0]


# --- text rules -----------------------------------------------------------

def test_token_after_a_terminal_code():
    codes = [ESC + "[31m", ESC + "[1;31m", ESC + "[K", ESC + "[m",
             ESC + "[01;31m" + ESC + "[K", "\\x1b[31m", "\\u001b[31m",
             "\\033[31m", "\x9b31m", "[31m"]
    for token in (GHP, AKIA, JWT, "npm_" + NEW_SHAPES["npm_"]):
        assert token not in _mask("see " + token + " end")
        for code in codes:
            text = "see " + code + token + ESC + "[0m end"
            assert _mask(text) == "see " + code + MARK + ESC + "[0m end", (
                token[:4], code)
    # The letter of an escaped line break hides a token in the same way.
    assert _mask("done\\n" + GHP + "\\nnext") == "done\\n" + MARK + "\\nnext"
    plain = (ESC + "[31mred" + ESC + "[0m and " + ESC + "[1;32mgreen text"
             + ESC + "[K" + ESC + "[0m, akia, ghp_import, [31mskip")
    assert redaction.redact_secret_like_text(plain) == (plain, 0)


def test_json_member():
    for key in ("password", "token", "api_key", "apiKey", "DB_PASSWORD",
                "pass", "smtp_pass", "client_secret", "private-key"):
        for text, shown in (
                ('{"%s": "%s", "n": 1}', '{"%s": "%s", "n": 1}'),
                ('{"%s":"%s"}', '{"%s":"%s"}'),
                ('{"%s" : "%s with \\" quote"}', '{"%s" : "%s"}'),
                ('{"%s": "%s, then the text ends', '{"%s": "%s'),
                ('"{\\"%s\\": \\"%s\\", \\"n\\": 1}"',
                 '"{\\"%s\\": \\"%s\\", \\"n\\": 1}"'),
                ('"{\\"%s\\":\\"%s\\\\\\" more\\"}"', '"{\\"%s\\":\\"%s\\"}"')):
            masked, count = redaction.redact_secret_like_text(text % (key, WORD))
            assert masked == shown % (key, MARK), (text, masked)
            assert count == 1, (text, count)
            assert _mask(masked) == masked, masked
    for text in ('{"password_hint": "none"}', '{"password": "short"}',
                 '{"password": ""}', '{"password": null}',
                 '{"password_hint": "the name of the first pet"}',
                 '{"tokens": "a list of many words"}',
                 '{\\"password\\": \\"short\\"}'):
        assert _mask(text) == text, text


def test_private_key_without_an_end_line():
    line = "MIIEpAIBAAKCAQEA" + RUN * 4 + "a1B2c3D4"
    last = "Zz9Yy8Xx7w=="
    for text, shown in (
            (BEGIN + "\n" + line + "\n" + last, MARK),
            (BEGIN + "\r\n" + line + "\r\n" + last + "\r\nThe key is cut.",
             MARK + "\r\nThe key is cut."),
            ("key:\n  " + BEGIN + "\n  " + line + "\n  " + last + "\n\nNext part",
             "key:\n  " + MARK + "\n\nNext part"),
            (BEGIN + "\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,A1B2\n\n"
             + line + "\n" + last, MARK),
            ('{"k": "' + BEGIN + "\\n" + line + "\\n" + last + '"}',
             '{"k": "' + MARK + '"}'),
            (BEGIN + " " + line + " " + last, MARK),
            ("private_key=" + BEGIN + "\n" + line + "\n" + last,
             "private_key=" + MARK)):
        masked = _mask(text)
        assert masked == shown, (text[:40], masked)
        assert _mask(masked) == masked, masked
    # A whole block, and a mention of the header in prose, stay as they were.
    assert _mask("a " + BEGIN + "\n" + line + "\n" + last + "\n" + END + " b"
                 ) == "a " + MARK + " b"
    assert _mask("The line " + BEGIN + " starts a key.") == (
        "The line " + MARK + " starts a key.")


def test_new_shapes_in_text():
    for start, body in NEW_SHAPES.items():
        for text in ("%s", "use %s now", "TOKEN_X %s,", '"%s"', "a/%s/b",
                     ESC + "[31m%s" + ESC + "[0m"):
            assert _mask(text % (start + body)) == text % MARK, (start, text)
    for text in ("npm_scripts", "asia-pacific-site", "hf_datasets", "SG.region",
                 "ghp_import", "pypi-server", "glpat-helper", "ASIA",
                 "xapp-control", "glpat-rotation-automation-service",
                 "xapp-2-frontend-application", "ya29.archive", "ATATT3x"):
        assert redaction.redact_secret_like_text(text) == (text, 0), text


def test_identifiers_stay_intact():
    text = ("commit " + HEX[:40] + "\nsha256: " + HEX + "\nid "
            "550e8400-e29b-41d4-a716-446655440000 at 2026-01-15T10:00:00Z")
    assert redaction.redact_secret_like_text(text) == (text, 0)


def test_positions_follow_the_new_rules():
    text = '{"password": "' + WORD + '"} ' + ESC + "[31m" + GHP + " tail"
    shown, count, positions = redaction._redact_secret_like_text_with_positions(
        text, [text.index("password"), text.index("tail")])
    assert count == 2, count
    assert positions == [shown.index("password"), shown.index("tail")], shown


# --- names ----------------------------------------------------------------

def test_run_after_a_token_and_a_slash():
    """The plain rule for a long run hid all of this text before the new shapes."""
    for token in ("ASIA" + "A1B2C3D4" * 2, "ATATT3x" + RUN * 2,
                  ESC + "[31mAKIA" + "A1B2C3D4" * 2):
        shown = _mask("use " + token + "/" + RUN * 3 + " now")
        assert RUN not in shown and shown.endswith(MARK + " now"), shown


def test_warning_shows_no_part_of_the_match():
    from storelib import write
    source = Path(redaction.__file__).read_text(encoding="utf-8")
    basic = base64.b64encode(("bob:" + WORD).encode()).decode()
    texts = [(head + value + tail, value) for head, value, tail in (
        ('{"password": "', WORD, '"}'), ('{\\"token\\": \\"', WORD, '\\"}'),
        ("password=", WORD, ""), ("\npass=", WORD, ""), ("Bearer ", WORD * 2, ""),
        ("Basic ", basic, ""), (BEGIN + "\n", RUN * 4, "\n" + END),
        ("sshpass -p ", WORD, ""), ("--password=", WORD, ""),
        ("mysql -p", WORD, ""), ("https://bob:", WORD, "@db.example.test"),
        ("", HEX, ""), ("", RUN * 5, ""), ("", GHP, ""), ("", JWT, ""),
        (ESC + "[31m", GHP, ""))]
    texts += [(head + body, head + body) for head, body in NEW_SHAPES.items()]
    for text, value in texts:
        for fields in ((text, ""), ("a note", text), ("a note", "", text)):
            shown = "\n".join(write._check_secrets(*fields))
            assert "possible secret-like text" in shown, text[:14]
            # The warning may name the rule, so its own text does not count.
            leaked = [part for part in (value[i:i + 5]
                                        for i in range(len(value) - 4))
                      if part in shown and part not in source]
            assert not leaked, (text[:14], shown)


def test_new_shapes_as_a_name():
    has = redaction.namespace_has_credential
    for start, body in NEW_SHAPES.items():
        token = start + body
        for form in (token, token.lower(), token.upper()):
            assert has(BASE + form), (start, form == token)
            assert has("project:c:/work/" + form + "/src"), start
    assert [name for name in ORDINARY if has(name)] == []


def test_hidden_forms_of_a_known_shape():
    has = redaction.namespace_has_credential
    body = RUN * 4
    for token in ("x_ghp_" + body, "ghp_" + body[:20] + "/" + body[20:],
                  "npm_" + body[:18] + "/" + body[18:36],
                  "ghp%5F" + body, "ghp%255F" + body, "ghp%25255F" + body):
        for form in (token, token.lower()):
            assert has(BASE + form), form[:12]
            masked = redaction.mask_namespace(BASE + form)
            assert MARK in masked, masked
            for part in (body[:18], body[20:]):
                assert part.lower() not in masked.lower(), masked


def test_labelled_run_variants():
    has = redaction.namespace_has_credential
    sha = HEX[:40]
    # 43 characters as base64url gives for 32 bytes, in parts below 40.
    split = ["k7Qz9xW2-mN4pL8vR1tY6_uB3cD5fG0hJ2kL9sQ4wE7",
             "k7Qz9xW2mN4p/L8vR1tY6uB3cD5fG0h/J2kL9sQ4wE7rT"]
    names = [label + sha for label in (
        "deploy-token/", "db_password/", "tokens/", "secrets/", "api-keys/",
        "my_deploy_token:", "token/v1-", "token/v1_")]
    names += ["token/" + run for run in split]
    for name in names:
        for form in (name, name.lower(), name + "/repo"):
            assert has(BASE + form), form
            masked = redaction.mask_namespace(BASE + form)
            assert MARK in masked and sha not in masked, masked
            assert "l9sq4we7" not in masked.lower(), masked


def test_mask_namespace_keeps_the_rest():
    mask = redaction.mask_namespace
    assert mask(BASE + GHP.lower() + "/src") == BASE + MARK + "/src"
    assert mask("project:git.example.test/token/" + HEX[:40] + "/repo") == (
        "project:git.example.test/token/" + MARK + "/repo")
    for name in ORDINARY + ["", "user:global", BASE + HEX[:40]]:
        assert mask(name) == name, name


# --- linear time ----------------------------------------------------------

def _cpu(check, text):
    started = time.process_time()
    check(text)
    return time.process_time() - started


def test_rules_are_linear_on_hostile_text():
    """CPU time, so that a loaded machine does not matter. At 256 KiB a linear
    rule set needs well below a second; a quadratic rule needs minutes."""
    size = 256 * 1024
    units = [
        '"password":"', '\\"password\\":\\"', '"password" ', 'password"',
        ESC + "[31m", ESC + "[", "[3", "\\x1b[31", "\\n", "\\", BEGIN,
        BEGIN + "\n", BEGIN + "\nAAAA x\n", BEGIN + "\\nAAAA", "-eyJ", "-eyJa",
        "glpat-", "glpat-" + RUN * 2 + ".", "npm_", "x_ghp_", "ghp_a/", "SG.",
        "SG." + RUN * 2 + ".", "sk_live_", "xapp-1-", "pypi-", "ya29.", "hf_",
        "ATATT3x", "ASIA", "token/", "token/a1-", "tokens/a1b2c3/", "key:",
        "%25", "%2525", "a.", "a:", "commit " + HEX[:40] + " ",
        "token=", "Bearer ", "Basic "]
    texts = [unit * (size // len(unit)) for unit in units]
    texts += [head + tail * size for head, tail in (
        (BEGIN + "\n", " "), (BEGIN + "\n", "A"), (BEGIN + "\n", "\n"),
        (BEGIN + " ", "A"), (BEGIN, "\\"), ('"password"', " "),
        ('"password": "', "x"), ('"password": "', "\\"),
        ('\\"password\\": \\"', "\\"), ("token/", "a1"), ("eyJ", "a"),
        (ESC + "[", "1"), ("token", " "))]
    for check in (redaction.redact_secret_like_text,
                  redaction.namespace_has_credential):
        for text in texts:
            spent = _cpu(check, text)
            assert spent < 8, (check.__name__, text[:24], round(spent, 1))


# --- auto-retain ----------------------------------------------------------

def _env(data, **extra):
    data.mkdir(parents=True, exist_ok=True)
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    env.update({"ZMEM_DATA": str(data), "ZMEM_HOST": "claude",
                "ZMEM_MODELS_DIR": str(data / "missing-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONUTF8": "1", **extra})
    return env


def _data(name):
    return Path(tempfile.mkdtemp(prefix=name + "-", dir=_SCRATCH)) / "data"


def _retain(env, message, namespace="project:retain758"):
    done = subprocess.run(
        [sys.executable, str(RETAIN_DRIVER), "--host", "claude", "--session",
         "s-758", "--namespace", namespace, "--transcript", "-"],
        input=json.dumps({
            "type": "user", "uuid": "u-1", "timestamp": "2026-10-01T00:00:00Z",
            "message": {"content": message}}),
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        env=dict(env, ZMEM_AUTO_RETAIN="1"))
    assert done.returncode == 0, done.stderr
    return done


def _items(data):
    return [item for path in data.glob("queue/*.json")
            for item in json.loads(path.read_text(encoding="utf-8"))]


def _files_with(data, value):
    value = value.lower()
    return [str(path.relative_to(data)) for path in data.rglob("*")
            if path.is_file() and (value in path.name.lower() or value.encode()
                                   in path.read_bytes().lower())]


def test_retained_line_with_a_pass_key():
    first = "remember: use the staging login"
    remote = {"ZMEM_REMOTE_URL": "http://hub.invalid/mcp"}
    for extra in ({}, remote):
        for line in ("pass=" + WORD, "  Pass : " + WORD):
            data = _data("pass")
            env = _env(data, **extra)
            _retain(env, first + "\n" + line + "\nand then deploy")
            assert _files_with(data, WORD) == [], (extra, line)
            items = _items(data)
            assert len(items) == 1, items
            message = items[0]["message"]
            assert message.startswith(first), message
            assert message.endswith(MARK + " and then deploy"), message
            assert items[0]["secret_warning"] is True, items
            # queue-list must show the masked message, not hide all of it.
            listed = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "store.py"), "queue-list",
                 "--namespace", "project:retain758", "--json"], env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=120)
            assert listed.returncode == 0, listed.stderr
            assert json.loads(listed.stdout)["items"][0]["message"] == message
            # The same turn again gives the same ID, so it is not queued twice.
            _retain(env, first + "\n" + line + "\nand then deploy")
            assert len(_items(data)) == 1, _items(data)


def test_retained_prose_is_unchanged():
    prose = "remember: CI pass= or all checks pass: then merge the branch"
    data = _data("prose")
    _retain(_env(data), prose)
    items = _items(data)
    assert [item["message"] for item in items] == [prose], items
    assert "secret_warning" not in items[0], items


def test_retained_commit_on_its_own_line():
    """The label is on the line before; the text is joined before that check."""
    data = _data("commit")
    _retain(_env(data), "remember: deploy commit\n" + HEX[:40])
    items = _items(data)
    assert [item["message"] for item in items] == [
        "remember: deploy commit " + HEX[:40]], items
    assert "secret_warning" not in items[0], items
    # The same run without a label is still masked.
    data = _data("run")
    _retain(_env(data), "remember: use this value\n" + HEX[:40])
    items = _items(data)
    assert [item["message"] for item in items] == [
        "remember: use this value " + MARK], items
    assert items[0]["secret_warning"] is True, items


# --- mined errors ---------------------------------------------------------

def _mine(data, texts, **extra):
    """Queue the tool errors of one OpenCode session; the queue afterwards."""
    import host
    project = data / "project"
    archive = data / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    project.mkdir(exist_ok=True)
    (archive / "session.jsonl").write_text("".join(json.dumps(
        {"harness": "opencode", "session_id": "s-758", "workdir": str(project),
         "role": "assistant", "blocks": [{"type": "tool", "text": text}]}) + "\n"
        for text in texts), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "store.py"), "mine-history",
         "--source", "opencode", "--transcript-dir", str(archive), "--queue"],
        env=_env(data, **extra), cwd=data, capture_output=True, text=True,
        encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    path = correction_queue.queue_path_for(
        host.resolve_namespace(project), data / "queue")
    return path, json.loads(path.read_text(encoding="utf-8"))


def _old_key(text):
    return "err|session|" + " ".join(text.split())[:120]


def test_mined_error_keeps_no_text_in_its_key():
    data = _data("mined")
    _path, items = _mine(data, [
        "Connection refused: password=" + WORD + "  for host one",
        "Connection refused: host two"], ZMEM_CAPTURE_MODE="auto")
    assert len({item["dedup_key"] for item in items}) == 2, items
    for item in items:
        assert "refused" not in item["dedup_key"], item["dedup_key"]
    # The "auto" mode masks the message, so the key was the only clear copy.
    assert _files_with(data / "queue", WORD) == [], items
    # The secret is masked before the hash, so a guess cannot be checked.
    from storelib.mine import _key_without_text
    text = "Connection refused: password=%s for host one"
    assert (_key_without_text(_old_key(text % WORD))
            == _key_without_text(_old_key(text % (WORD + "x9"))))


def test_mined_error_is_queued_once_with_an_old_or_a_new_key():
    texts = ["Connection refused: password=" + WORD + "  for host one",
             "Connection refused: host | two"]
    data = _data("mined-keys")
    path, items = _mine(data, texts)
    assert len(_mine(data, texts)[1]) == 2, "new keys"
    # A queue of an older version: the key holds the text.
    old = [dict(item, dedup_key=_old_key(text))
           for item, text in zip(items, texts)]
    path.write_text(json.dumps(old), encoding="utf-8")
    assert len(_mine(data, texts)[1]) == 2, "old keys"
    # One entry of each kind, and one new error.
    path.write_text(json.dumps([old[0], items[1]]), encoding="utf-8")
    after = _mine(data, texts + ["Connection refused: host three"])[1]
    assert len(after) == 3 and "three" in after[2]["message"], after
    assert after[0]["dedup_key"] == _old_key(texts[0]), after[0]


def test_damaged_queue_message_hides_the_name():
    body = RUN * 4
    for name in ("project:ghp_" + body, BASE + "ghp_" + body.lower(),
                 "project:git.example.test/token/" + HEX[:40]):
        data = _data("damaged")
        env = _env(data)
        path = correction_queue.queue_path_for(name, data / "queue")
        path.parent.mkdir(parents=True)
        path.write_text("{damaged", encoding="utf-8")
        done = _retain(env, "remember: always run the linter first", name)
        log = (data / "zmem-retain.log").read_text(encoding="utf-8")
        for shown in (log, done.stderr, done.stdout):
            assert body.lower() not in shown.lower(), shown
            assert HEX[:40] not in shown, shown
        for shown in (log, done.stderr):
            assert "corrupt queue file kept as" in shown, shown
    # An ordinary name is still shown, so that a person can find the file.
    data = _data("damaged-plain")
    path = correction_queue.queue_path_for("project:plain758", data / "queue")
    path.parent.mkdir(parents=True)
    path.write_text("{damaged", encoding="utf-8")
    done = _retain(_env(data), "remember: always run the linter first",
                   "project:plain758")
    assert "project_cplain758.json.corrupt-" in done.stderr, done.stderr


def test_capture_mode_off_does_not_stop_auto_retain():
    """The owner kept this (AC8), so README has to name it."""
    for extra in ({}, {"ZMEM_REMOTE_URL": "http://hub.invalid/mcp"}):
        for switch, count in ((("ZMEM_CAPTURE_MODE", "off"), 1),
                              (("ZMEM_CAPTURE", "0"), 0)):
            data = _data("mode-off")
            _retain(_env(data, **extra, **dict([switch])),
                    "remember: always run the linter first")
            assert len(_items(data)) == count, (extra, switch)
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    text = " ".join(readme.split())
    assert "`ZMEM_CAPTURE_MODE=off` does not stop auto-retain" in text


# --- queue-add ------------------------------------------------------------

def _queue_add(env, namespace, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "store.py"), "queue-add",
         "--namespace", namespace, "--type", "fact", "--message", "note one",
         *extra], env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=120)


def test_queue_add_refuses_the_name_in_remote_mode():
    body = RUN * 4
    remote = {"ZMEM_REMOTE_URL": "http://hub.invalid/mcp"}
    for name in ("project:ghp_" + body, "project:ghp_" + body.lower()):
        for extra in ((), ("--json",)):
            data = _data("queue-add")
            done = _queue_add(_env(data, **remote), name, *extra)
            assert done.returncode == 2, (done.returncode, done.stderr)
            assert REFUSED in done.stderr, done.stderr
            assert body.lower() not in (done.stdout + done.stderr).lower()
            assert _files_with(data, body) == []
            assert not (data / "queue").exists()
    data = _data("queue-add-plain")
    done = _queue_add(_env(data, **remote), "project:plain758")
    assert done.returncode == 0, done.stderr
    assert [item["message"] for item in _items(data)] == ["note one"]


# --- write tools that call the hub ----------------------------------------

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _hub(**extra):
    """The environment of a hub client. Yields its data folder and the calls."""
    data = _data("client")
    calls = []

    async def answer(_token, tool, arguments):
        calls.append((tool, arguments))
        return {"result": "stored", "id": "m-1", "warnings": []}

    env = _env(data, ZMEM_HOME=str(REPO_ROOT), ZMEM_QUERY_CONTEXT="0",
               ZMEM_MCP_URL="http://hub.invalid/mcp", ZMEM_MCP_TOKEN="test-758",
               **extra)
    with mock.patch.dict(os.environ, env, clear=True), \
            fake_mcp_hub.fake_client(answer):
        yield data, calls


@contextlib.contextmanager
def _hermes(**extra):
    agent = types.ModuleType("agent")
    agent.memory_provider = types.ModuleType("agent.memory_provider")
    agent.memory_provider.MemoryProvider = type("MemoryProvider", (), {})
    with _hub(**extra) as (data, calls), mock.patch.dict(sys.modules, {
            "agent": agent, "agent.memory_provider": agent.memory_provider}):
        module = _load("zmem_hermes_758", REPO_ROOT / "hermes-plugin" / "__init__.py")
        provider = module.ZmemMemoryProvider()
        provider.initialize("s-758", hermes_home=str(data))
        assert provider._remote_active()
        calls.clear()
        yield module, provider, calls


HERMES_WRITES = (
    ("zmem_add", {"type": "fact", "content": "use bun here"}),
    ("zmem_update", {"id": "m-1", "content": "use bun here"}),
    ("zmem_session_end", {"note": "use bun here"}))


def test_hermes_write_tools_refuse_the_name():
    body = RUN * 4
    for name in ("project:ghp_" + body, "project:ghp_" + body.lower()):
        with _hermes() as (_module, provider, calls):
            for tool, args in HERMES_WRITES:
                shown = provider.handle_tool_call(tool, {**args, "namespace": name})
                assert calls == [], tool
                assert REFUSED in json.loads(shown)["error"], (tool, shown)
                assert body.lower() not in shown.lower(), tool
            # Also the name that the provider resolved itself.
            provider._namespace = name
            for tool, args in (HERMES_WRITES[0], HERMES_WRITES[2]):
                shown = provider.handle_tool_call(tool, dict(args))
                assert calls == [] and REFUSED in shown, (tool, shown)
            # A row under such a name can still be changed or taken back by ID.
            for tool, args in (
                    ("zmem_update", {"id": "m-1", "content": "use bun here"}),
                    ("zmem_supersede", {"id": "m-1", "reason": "it was wrong"}),
                    ("zmem_invalidate", {"id": "m-1", "reason": "it was wrong"})):
                calls.clear()
                provider.handle_tool_call(tool, args)
                assert len(calls) == 1, (tool, calls)
                assert body.lower() not in json.dumps(calls).lower(), tool


def test_hermes_write_tools_send_an_ordinary_name():
    with _hermes() as (_module, provider, calls):
        for tool, args in HERMES_WRITES:
            calls.clear()
            provider.handle_tool_call(tool, {**args, "namespace": "project:plain758"})
            assert [sent["namespace"] for _tool, sent in calls] == [
                "project:plain758"], (tool, calls)


def test_hermes_writes_nothing_when_the_check_cannot_run():
    with _hermes() as (_module, provider, calls):
        # A store checkout without redaction.py.
        empty = _data("empty-home")
        empty.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"ZMEM_HOME": str(empty)}):
            for tool, args in HERMES_WRITES:
                shown = provider.handle_tool_call(
                    tool, {**args, "namespace": "project:plain758"})
                assert calls == [], (tool, calls)
                assert "namespace_check_unavailable" in shown, (tool, shown)
        # An older checkout has the file, but not the check.
        old = _data("old-home") / "skills" / "memory" / "scripts"
        old.mkdir(parents=True)
        (old / "redaction.py").write_text("SECRET_PATTERNS = []\n",
                                          encoding="utf-8")
        (old / "store.py").write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ZMEM_HOME": str(old.parents[2])}):
            shown = provider.handle_tool_call(
                "zmem_add", {"type": "fact", "content": "use bun here",
                             "namespace": "project:plain758"})
            assert calls == [], calls
            assert "namespace_check_unavailable" in shown, shown
            assert "too old" in shown and "ZMEM_HOME" in shown, shown


def test_opencode_write_refuses_the_name():
    body = RUN * 4
    request = {"session_id": "ses-758", "content": "use bun here", "type": "fact"}
    for name in ("project:ghp_" + body, "project:ghp_" + body.lower()):
        with _hub() as (_data_dir, calls):
            bridge = _load("zmem_bridge_758", SCRIPTS_DIR / "opencode_bridge.py")
            result = bridge.run_capture_request({**request, "namespace": name})
            assert calls == [], calls
            assert (result["ok"], result["reason"]) == (False, REFUSED), result
            assert body.lower() not in json.dumps(result).lower(), result
            result = bridge.run_capture_request(
                {**request, "namespace": "project:plain758"})
            assert [sent["namespace"] for _tool, sent in calls] == [
                "project:plain758"], (calls, result)


# --- procedures -----------------------------------------------------------

def test_procedure_folder_name():
    from storelib import procedures
    pid = "0f1e2d3c-0000-4000-8000-000000000000"
    body = RUN * 4
    folder = procedures._safe_skill_name
    for title in ("Deploy with ghp_" + body, "Deploy with ghp_" + body.lower(),
                  "Deploy with GHP_" + body.upper(), "glpat-" + RUN * 2,
                  AKIA.lower() + " rotation", "Use ghp\u200c_" + body):
        assert folder(title, pid) == "zmem-procedure-0f1e2d3c", title[:14]
    for title, name in (("Rotate the deploy key", "rotate-the-deploy-key"),
                        ("Fix npm_scripts", "fix-npm-scripts"),
                        ("Release 0.176.1: checks", "release-0-176-1-checks")):
        assert folder(title, pid) == "zmem-procedure-" + name, title
    # The command that makes a procedure refuses such a title.
    for title in ("Deploy with ghp_" + body, "Use glpat-" + RUN * 2):
        try:
            procedures._require_text("title", title)
        except procedures.ProcedureError as exc:
            assert not re.search(RUN, str(exc)), exc
        else:
            raise AssertionError(title[:14])


def _main():
    failed = 0
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            try:
                check()
                print("PASS", name, flush=True)
            except Exception as exc:  # noqa: BLE001 - report each case
                failed += 1
                print("FAIL", name, type(exc).__name__, str(exc)[:600], flush=True)
    print("Ran %d tests, %d failed" % (
        sum(n.startswith("test_") for n in globals()), failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    _main()
