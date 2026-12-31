"""Issue #733: doctor reads the hook trust state that Codex writes.

Codex keys ``hooks.state`` per handler: ``{source}:{event}:{group}:{handler}``.
A plugin source is ``{plugin_id}:{path inside the plugin}``; a config-file
source is the hooks file path (openai/codex ``hook_key`` and
``plugin_hook_key_source``).
"""
import json
import os
import sys
from pathlib import Path

import pytest

import _store_guard  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "memory" / "scripts"))
import doctor  # noqa: E402

MANIFEST = REPO_ROOT / "hooks" / "hooks.codex.json"
PLUGIN_SOURCE = "zmem@zmem:hooks/hooks.codex.json"
APPROVED = {"trusted_hash": "sha256:abc"}


@pytest.fixture(autouse=True)
def _no_ambient_codex_home(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)


def _labels(event):
    """(event label, group, handler) for every handler of the shipped file."""
    groups = json.loads(MANIFEST.read_text(encoding="utf-8"))["hooks"][event]
    label = doctor._snake_event(event)
    return [(label, g, h) for g, group in enumerate(groups)
            for h in range(len(group["hooks"]))]


def _keys(source, events):
    return [f"{source}:{label}:{g}:{h}"
            for event in events for label, g, h in _labels(event)]


def _all_events():
    return list(json.loads(MANIFEST.read_text(encoding="utf-8"))["hooks"])


def _home(tmp_path, state, plugins=None):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for key, entry in state.items():
        lines.append(f"[hooks.state.'{key}']")
        for name, value in entry.items():
            lines.append(f"{name} = {json.dumps(value)}")
    for name, entry in (plugins or {}).items():
        lines.append(f"[plugins.'{name}']")
        for key, value in entry.items():
            lines.append(f"{key} = {json.dumps(value)}")
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def _check(tmp_path, state, repo_root=REPO_ROOT, plugins=None):
    check = doctor._check_codex_manifest_trust(
        _home(tmp_path, state, plugins), repo_root)
    assert check["id"] == "untrusted-hook", check
    return check


def test_real_shape_passes(tmp_path):
    entry = {"trusted_hash": "sha256:abc", "enabled": True}
    check = _check(tmp_path, {k: entry for k in _keys(PLUGIN_SOURCE, _all_events())})
    assert check["status"] == "pass", check
    assert check["details"]["trusted"] == ["pre_tool_use", "session_start"], check
    # doctor cannot tell whether the approval covers the present hook text.
    assert "does not compute" in check["summary"], check
    assert "after every upgrade" in check["summary"], check


def test_hooks_file_path_source_passes(tmp_path):
    check = _check(tmp_path, {k: APPROVED
                              for k in _keys(str(MANIFEST), _all_events())})
    assert check["status"] == "pass", check


def test_partial_approval(tmp_path):
    check = _check(tmp_path, {k: APPROVED
                              for k in _keys(PLUGIN_SOURCE, ["SessionStart"])})
    assert check["status"] == "warn", check
    assert check["summary"] == "untrusted-hook pre_tool_use", check
    assert check["details"]["missing"] == ["pre_tool_use"], check
    assert check["details"]["disabled"] == [], check


def test_disabled_handler(tmp_path):
    state = {k: APPROVED for k in _keys(PLUGIN_SOURCE, _all_events())}
    for key in _keys(PLUGIN_SOURCE, ["PreToolUse"]):
        state[key] = {"trusted_hash": "sha256:abc", "enabled": False}
    check = _check(tmp_path, state)
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == ["pre_tool_use"], check
    assert check["details"]["disabled"] == ["pre_tool_use"], check
    assert "disabled" in check["summary"], check


def test_nothing_approved(tmp_path):
    config = _home(tmp_path, {}) / ".codex" / "config.toml"
    before = (config.read_bytes(), sorted(tmp_path.rglob("*")), MANIFEST.read_bytes())
    check = doctor._check_codex_manifest_trust(tmp_path, REPO_ROOT)
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == ["pre_tool_use", "session_start"], check
    assert (config.read_bytes(), sorted(tmp_path.rglob("*")),
            MANIFEST.read_bytes()) == before


@pytest.mark.parametrize("source", [
    "other@zmem:hooks/hooks.codex.json",
    "zmem@zmem:hooks/other.json",
    "/somewhere/else/hooks/hooks.codex.json",
])
def test_another_source_does_not_count(tmp_path, source):
    check = _check(tmp_path, {k: APPROVED
                              for k in _keys(source, _all_events())})
    assert check["details"]["missing"] == ["pre_tool_use", "session_start"], check


def test_invented_shape_does_not_count(tmp_path):
    check = _check(tmp_path, {str(REPO_ROOT): {"session_start": "trusted",
                                               "pre_tool_use": "trusted"}})
    assert check["details"]["missing"] == ["pre_tool_use", "session_start"], check


def test_enabled_without_a_hash_is_not_approved(tmp_path):
    check = _check(tmp_path, {k: {"enabled": True}
                              for k in _keys(PLUGIN_SOURCE, _all_events())})
    assert check["details"]["missing"] == ["pre_tool_use", "session_start"], check


def test_every_handler_of_an_event_is_required(tmp_path):
    repo = tmp_path / "repo"
    (repo / "hooks").mkdir(parents=True)
    handler = {"type": "command", "command": "x"}
    (repo / "hooks" / "hooks.codex.json").write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [handler, handler]}]}}),
        encoding="utf-8")
    first = f"{PLUGIN_SOURCE}:pre_tool_use:0:0"
    check = _check(tmp_path / "home", {first: APPROVED}, repo)
    assert check["details"]["missing"] == ["pre_tool_use"], check
    both = {first: APPROVED, f"{PLUGIN_SOURCE}:pre_tool_use:0:1": APPROVED}
    assert _check(tmp_path / "home", both, repo)["status"] == "pass"


@pytest.mark.parametrize("groups", [[], [{}], [{"hooks": []}], "x"])
def test_registered_event_without_handlers_is_not_a_pass(tmp_path, groups):
    repo = tmp_path / "repo"
    (repo / "hooks").mkdir(parents=True)
    (repo / "hooks" / "hooks.codex.json").write_text(
        json.dumps({"hooks": {"PreToolUse": groups}}), encoding="utf-8")
    check = _check(tmp_path / "home", {}, repo)
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == ["pre_tool_use"], check


BOTH = ["pre_tool_use", "session_start"]
OLD_SOURCE = "zmem@old:hooks/hooks.codex.json"
NEW_SOURCE = "zmem@new:hooks/hooks.codex.json"
ON, OFF = {"enabled": True}, {"enabled": False}


def _all(source, entry=APPROVED):
    return {k: entry for k in _keys(source, _all_events())}


def test_approvals_are_not_merged_across_sources(tmp_path):
    repo = tmp_path / "repo"
    (repo / "hooks").mkdir(parents=True)
    handler = {"type": "command", "command": "x"}
    hooks_file = repo / "hooks" / "hooks.codex.json"
    hooks_file.write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [handler, handler]}]}}),
        encoding="utf-8")
    state = {f"{PLUGIN_SOURCE}:pre_tool_use:0:0": APPROVED,
             f"{hooks_file}:pre_tool_use:0:1": APPROVED}
    check = _check(tmp_path / "home", state, repo)
    assert check["details"]["missing"] == ["pre_tool_use"], check


@pytest.mark.parametrize("plugin", ["zmemx@mk", "zmem-fork@mk"])
def test_a_plugin_name_that_only_starts_with_zmem(tmp_path, plugin):
    check = _check(tmp_path, _all(f"{plugin}:hooks/hooks.codex.json"))
    assert check["details"]["missing"] == BOTH, check


@pytest.mark.parametrize("entry", [
    {"trusted_hash": ""}, {"trusted_hash": 5}, {"trusted_hash": True},
    {"trusted_hash": "sha256:abc", "enabled": "false"},
    {"trusted_hash": "sha256:abc", "enabled": 0},
])
def test_a_wrong_value_type_is_not_approved(tmp_path, entry):
    check = _check(tmp_path, _all(PLUGIN_SOURCE, entry))
    assert check["details"]["missing"] == BOTH, check


def test_stale_plugin_approval_does_not_hide_the_current_one(tmp_path):
    plugins = {"zmem@old": OFF, "zmem@new": ON}
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["details"]["missing"] == BOTH, check


def test_current_plugin_disabled_handlers_are_reported(tmp_path):
    state = {**_all(OLD_SOURCE), **_all(NEW_SOURCE, {"enabled": False})}
    check = _check(tmp_path, state, plugins={"zmem@old": OFF, "zmem@new": ON})
    assert check["details"]["disabled"] == BOTH, check


def test_every_enabled_plugin_needs_approval(tmp_path):
    plugins = {"zmem@old": {}, "zmem@new": ON}
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["details"]["missing"] == BOTH, check
    # The warning names only the plugin that needs the approval.
    assert "to approve or enable: zmem@new)" in check["summary"], check
    state = {**_all(OLD_SOURCE), **_all(NEW_SOURCE)}
    assert _check(tmp_path, state, plugins=plugins)["status"] == "pass"


def test_a_disabled_plugin_is_not_required(tmp_path):
    plugins = {"zmem@old": OFF, "zmem@new": ON}
    check = _check(tmp_path, _all(NEW_SOURCE), plugins=plugins)
    assert check["status"] == "pass", check


def test_the_plugin_default_applies_without_an_explicit_setting(tmp_path):
    plugins = {"_default": OFF, "zmem@old": {}}
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["details"]["missing"] == BOTH, check


def test_hooks_file_counts_when_no_listed_plugin_is_enabled(tmp_path):
    check = _check(tmp_path, _all(str(MANIFEST)), plugins={"zmem@old": OFF})
    assert check["status"] == "pass", check


def test_other_plugins_listed_keeps_the_source_rule(tmp_path):
    check = _check(tmp_path, _all(PLUGIN_SOURCE), plugins={"other@mk": ON})
    assert check["status"] == "pass", check


def _cache(tmp_path, marketplace):
    (tmp_path / ".codex" / "plugins" / "cache" / marketplace / "zmem" / "1.0.0"
     ).mkdir(parents=True)


def test_a_path_that_differs_in_case_is_another_file(tmp_path):
    hooks_file = tmp_path / "Repo" / "hooks" / "hooks.codex.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_bytes(MANIFEST.read_bytes())
    other = tmp_path / "repo" / "hooks" / "hooks.codex.json"
    check = _check(tmp_path / "home", _all(str(other)), tmp_path / "Repo")
    # Only Windows treats the two spellings as the same file.
    same_file = os.path.normcase("A") != "A"
    assert check["status"] == ("pass" if same_file else "warn"), check
    assert check["details"]["missing"] == ([] if same_file else BOTH), check


@pytest.mark.parametrize("plugins", [{"zmem@old": ON}, {"zmem@old": OFF}, None])
def test_an_installed_plugin_that_is_not_listed_needs_approval(tmp_path, plugins):
    _cache(tmp_path, "new")
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == BOTH, check
    assert ("(in the Codex plugin cache but not in config.toml: zmem@new; "
            "approve it, or remove the folder if it is a leftover)"
            in check["summary"]), check
    # Never tell the user to enable a folder that can be a leftover.
    assert "enable" not in check["summary"], check
    state = {**_all(OLD_SOURCE), **_all(NEW_SOURCE)}
    assert _check(tmp_path, state, plugins=plugins)["status"] == "pass"


@pytest.mark.parametrize("plugins", [
    {"zmem@old": ON, "zmem@new": OFF},
    {"zmem@old": ON, "zmem@new": OFF, "_default": OFF},
])
def test_an_installed_plugin_that_is_off_is_not_required(tmp_path, plugins):
    _cache(tmp_path, "new")
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["status"] == "pass", check


@pytest.mark.parametrize("new", [{}, {"zmem@new": {}}])
def test_an_installed_plugin_that_is_off_only_by_default(tmp_path, new):
    """Another configuration layer can enable it, and doctor cannot see that."""
    _cache(tmp_path, "new")
    plugins = {"_default": OFF, "zmem@old": ON, **new}
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == BOTH, check
    assert ("(off only by plugins._default in the user config.toml, the only "
            "configuration that doctor reads: zmem@new; approve it if another "
            "configuration layer enables it, or remove the folder if it is a "
            "leftover)" in check["summary"]), check
    assert "to approve or enable" not in check["summary"], check
    state = {**_all(OLD_SOURCE), **_all(NEW_SOURCE)}
    assert _check(tmp_path, state, plugins=plugins)["status"] == "pass"


def test_an_installed_plugin_with_an_invalid_setting_is_not_off(tmp_path):
    _cache(tmp_path, "new")
    plugins = {"zmem@old": ON, "zmem@new": {"enabled": "false"}}
    check = _check(tmp_path, _all(OLD_SOURCE), plugins=plugins)
    assert check["status"] == "warn", check
    assert "(plugins to approve or enable: zmem@new)" in check["summary"], check


def test_an_empty_cache_folder_is_not_an_installed_plugin(tmp_path):
    (tmp_path / ".codex" / "plugins" / "cache" / "left" / "zmem").mkdir(parents=True)
    check = _check(tmp_path, _all(OLD_SOURCE), plugins={"zmem@old": ON})
    assert check["status"] == "pass", check


def test_each_plugin_is_named_with_its_own_advice(tmp_path):
    _cache(tmp_path, "left")
    check = _check(tmp_path, {}, plugins={"zmem@old": ON})
    assert "(plugins to approve or enable: zmem@old)" in check["summary"], check
    assert "not in config.toml: zmem@left;" in check["summary"], check


def test_the_plugin_default_turns_off_a_plugin_that_is_not_listed(tmp_path):
    plugins = {"_default": OFF}
    check = _check(tmp_path, _all(PLUGIN_SOURCE), plugins=plugins)
    assert check["details"]["missing"] == BOTH, check
    # A hooks file is not a plugin, so its approval still counts.
    assert _check(tmp_path, _all(str(MANIFEST)), plugins=plugins)["status"] == "pass"


def test_an_unreadable_plugin_cache_is_not_a_pass(tmp_path, monkeypatch):
    real = os.listdir

    def deny(path="."):
        if Path(path).name == "cache":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", deny)
    check = _check(tmp_path, _all(OLD_SOURCE), plugins={"zmem@old": ON})
    assert check["status"] == "warn", check
    assert "plugin cache" in check["summary"], check


# Issue #764: the Codex home, unreadable files and each plugin's own handlers.
def _relocate(tmp_path, monkeypatch):
    """A CODEX_HOME folder, and an empty ~/.codex that must not be read."""
    home = tmp_path / "home"
    _home(home, {})
    elsewhere = tmp_path / "elsewhere"
    _home(elsewhere, _all(PLUGIN_SOURCE), {"zmem@zmem": ON})
    codex_home = elsewhere / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    return home, codex_home


def test_codex_home_is_read_and_named(tmp_path, monkeypatch):
    home, codex_home = _relocate(tmp_path, monkeypatch)
    check = doctor._check_codex_manifest_trust(home, REPO_ROOT)
    assert check["status"] == "pass", check
    assert check["details"]["codex_home"] == str(codex_home), check
    for other in doctor._check_codex_memory_and_trust(home, tmp_path, REPO_ROOT):
        assert other["details"]["codex_home"] == str(codex_home), other
        assert other["details"]["config_path"] == str(codex_home / "config.toml")


def test_codex_home_covers_the_plugin_cache(tmp_path, monkeypatch):
    home, codex_home = _relocate(tmp_path, monkeypatch)
    (codex_home / "plugins" / "cache" / "new" / "zmem" / "1.0.0").mkdir(parents=True)
    check = doctor._check_codex_manifest_trust(home, REPO_ROOT)
    assert "zmem@new" in check["summary"], check
    release = codex_home / "plugins" / "cache" / "personal" / "zmem" / "9.9.9"
    release.mkdir(parents=True)
    found = doctor._check_release_directories(home)
    assert found["details"]["codex_home"] == str(codex_home), found
    paths = [entry["path"] for entry in found["details"]["offending"]]
    assert str(release) in paths, found


def test_an_empty_codex_home_means_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "")
    check = _check(tmp_path, _all(PLUGIN_SOURCE))
    assert check["status"] == "pass", check
    assert check["details"]["codex_home"] == str(tmp_path / ".codex"), check


def _not_toml(path):
    path.write_text("[features\nmemories = = true\n", encoding="utf-8")


def _not_utf8(path):
    path.write_bytes(b"\xff\xfe[features]\n")


def _not_a_file(path):
    path.mkdir()


@pytest.mark.parametrize("damage", [_not_toml, _not_utf8, _not_a_file])
def test_a_damaged_config_warns_and_is_named(tmp_path, damage):
    if damage is _not_toml and doctor._tomllib is None:
        pytest.skip("without tomllib doctor cannot tell that TOML is invalid")
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    damage(config)
    checks = doctor._check_codex_memory_and_trust(tmp_path, tmp_path, REPO_ROOT)
    checks.append(doctor._check_codex_manifest_trust(tmp_path, REPO_ROOT))
    assert [c["id"] for c in checks] == [
        "codex-native-memory", "codex-hook-trust", "untrusted-hook"]
    for check in checks:
        assert check["status"] == "warn", check
        assert str(config) in check["summary"], check


@pytest.mark.parametrize("name", ["features", "memories", "plugins"])
def test_a_config_value_that_is_not_a_table_warns(tmp_path, name):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(f"{name} = 1\n", encoding="utf-8")
    checks = doctor._check_codex_memory_and_trust(tmp_path, tmp_path, REPO_ROOT)
    checks.append(doctor._check_codex_manifest_trust(tmp_path, REPO_ROOT))
    for check in checks:
        assert check["status"] == "warn", check
        assert str(config) in check["summary"], check
        assert f"{name} is not a table" in check["summary"], check


CACHED = "zmem@mk:hooks/hooks.codex.json"


def _plugin(tmp_path, content, version="1.0.0", marketplace="mk"):
    """A cached plugin whose own hooks manifest holds ``content``."""
    path = (tmp_path / ".codex" / "plugins" / "cache" / marketplace / "zmem"
            / version / "hooks" / "hooks.codex.json")
    path.parent.mkdir(parents=True)
    if content is not None:
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_text(text, encoding="utf-8")
    return path


def _shipped():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _one_more():
    manifest = _shipped()
    manifest["hooks"]["PreToolUse"].append(
        {"hooks": [{"type": "command", "command": "x"}]})
    return manifest


def test_a_handler_that_only_the_cached_plugin_has_needs_approval(tmp_path):
    _plugin(tmp_path, _one_more())
    check = _check(tmp_path, _all(CACHED), plugins={"zmem@mk": ON})
    assert check["status"] == "warn", check
    assert check["details"]["missing"] == ["pre_tool_use"], check
    assert "zmem@mk" in check["summary"], check
    assert check["details"]["missing_by_plugin"] == {
        "zmem@mk": ["pre_tool_use"]}, check
    index = len(_shipped()["hooks"]["PreToolUse"])
    state = {**_all(CACHED), f"{CACHED}:pre_tool_use:{index}:0": APPROVED}
    assert _check(tmp_path, state, plugins={"zmem@mk": ON})["status"] == "pass"


def test_an_event_that_only_the_cached_plugin_registers(tmp_path):
    handler = {"hooks": [{"type": "command", "command": "x"}]}
    _plugin(tmp_path, {"hooks": {"PreToolUse": [handler]}})
    repo = tmp_path / "repo"
    (repo / "hooks").mkdir(parents=True)
    (repo / "hooks" / "hooks.codex.json").write_text(
        json.dumps({"hooks": {"SessionStart": [handler]}}), encoding="utf-8")
    check = _check(tmp_path, {}, repo, plugins={"zmem@mk": ON})
    assert check["details"]["registered"] == ["pre_tool_use"], check
    assert check["details"]["missing"] == ["pre_tool_use"], check
    state = {f"{CACHED}:pre_tool_use:0:0": APPROVED}
    assert _check(tmp_path, state, repo, plugins={"zmem@mk": ON})["status"] == "pass"


@pytest.mark.parametrize("content", [
    "{not json", [], {"hooks": []}, {"hooks": {"PreToolUse": "x"}},
    {"hooks": {"PreToolUse": [{}]}},
    {"hooks": {"SessionStart": [{"hooks": [None]}]}},
])
def test_a_malformed_cached_manifest_warns_and_is_named(tmp_path, content):
    path = _plugin(tmp_path, content)
    check = _check(tmp_path, _all(CACHED), plugins={"zmem@mk": ON})
    assert check["status"] == "warn", check
    assert str(path) in check["summary"], check


@pytest.mark.parametrize("cached", [False, True])
def test_a_missing_cached_manifest_is_said(tmp_path, cached):
    if cached:
        _plugin(tmp_path, None)
    check = _check(tmp_path, _all(CACHED), plugins={"zmem@mk": ON})
    assert check["status"] == "pass", check
    assert "no cached hooks manifest for zmem@mk" in check["summary"], check
    assert check["details"]["checkout_handlers_for"] == ["zmem@mk"], check


@pytest.mark.parametrize("older,active", [
    ("0.9.0", "0.10.0"),
    ("1.0.0-rc.1", "1.0.0"),
    ("1.0.0-rc.2", "1.0.0-rc.10"),
    ("9.0.0", "local"),
])
def test_the_manifest_of_the_version_that_codex_loads(tmp_path, older, active):
    _plugin(tmp_path, _shipped(), version=older)
    _plugin(tmp_path, _one_more(), version=active)
    check = _check(tmp_path, _all(CACHED), plugins={"zmem@mk": ON})
    assert check["details"]["missing"] == ["pre_tool_use"], check


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
