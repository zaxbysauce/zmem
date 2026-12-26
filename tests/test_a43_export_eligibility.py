"""The export's source-changed check covers the eligibility rule (issue #736)."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import patch

import test_training_exporter as export_fixtures
from storelib import training as exporter

# The clock is pinned through ZMEM_TEST_NOW, so an expiry date can pass while
# no stored value changes.
BEFORE_EXPIRY = "2030-01-01T00:00:00Z"
EXPIRY = "2030-06-01T00:00:00Z"
AFTER_EXPIRY = "2031-01-01T00:00:00Z"

# Computed by the exporter as it was before issue #736. A change here refuses
# every snapshot name that is already in use.
BASE_SELECTION_SHA256 = "709549423ce7c76928de4e8199fa33216e0afd0bccd2a1fab2a2fec51a92e123"


@contextmanager
def _case():
    """Two exportable captures; the first memory has a future expiry date."""
    case = export_fixtures.TrainingExporterTests()
    case.setUp()
    try:
        case._seed_capture()
        case._seed_capture(capture_id="cap-2", task_id="task-2", memory_id="mem-2",
                           evidence_id="ev-2", event_id="event-2", fixture_suffix="-second")
        _expire(case, "mem-1", EXPIRY)
        with patch.dict(os.environ, {"ZMEM_TEST_NOW": BEFORE_EXPIRY}):
            yield case
    finally:
        case.tearDown()


def _expire(case, memory_id, inject_until):
    case.conn.execute(
        "INSERT INTO memory_expiry (memory_id, inject_until, expiry_class) VALUES (?, ?, ?)",
        (memory_id, inject_until, "fixture"),
    )
    case.conn.commit()


def _add_label(case):
    case.conn.execute("UPDATE memory SET taint='untrusted_web' WHERE id='mem-1'")
    case.conn.commit()


def _pass_expiry(case):
    os.environ["ZMEM_TEST_NOW"] = AFTER_EXPIRY


def _export(case, snapshot_id):
    destination = case._path_root / "dataset"
    exporter.write_training_views(
        case.conn, out_dir=str(destination), namespace="project:demo",
        snapshot_id=snapshot_id, reviewer_confirmed=True,
    )
    return json.loads((destination / "manifest.json").read_text(encoding="utf-8"))


def _assert_change_stops_export(change, *, during, message):
    """Apply ``change`` after the named exporter step and expect a refusal."""
    original = getattr(exporter, during)
    changed = []
    with _case() as case:
        def step_then_change(*args, **kwargs):
            result = original(*args, **kwargs)
            if not changed:
                changed.append(True)
                change(case)
            return result

        with patch.object(exporter, during, side_effect=step_then_change):
            with unittest.TestCase().assertRaisesRegex(exporter.TrainingExportError, message):
                _export(case, "during")
        assert changed == [True]
        assert not (case._path_root / "dataset").exists()
        assert list(case._path_root.glob(".training-staging-*")) == []
        assert not case.conn.in_transaction


def test_label_changes_during_export():
    _assert_change_stops_export(
        _add_label, during="_write_parquet", message="changed during export")


def test_expiry_passes_during_export():
    _assert_change_stops_export(
        _pass_expiry, during="_write_parquet", message="changed during export")


def test_expiry_passes_between_selection_and_fingerprint():
    # Both selection passes and the first fingerprint share one time, so the
    # fingerprint describes the rows that were selected.
    for step in ("_build_rows", "_build_preference_rows"):
        _assert_change_stops_export(
            _pass_expiry, during=step, message="changed during export")


def test_change_after_snapshot_binding_stops_publication():
    for change in (_add_label, _pass_expiry):
        _assert_change_stops_export(
            change, during="_bind_export_snapshot",
            message="changed after snapshot binding")


def test_name_is_bound_to_eligibility():
    for change in (_add_label, _pass_expiry):
        with _case() as case:
            first = _export(case, "name")
            assert first["row_counts"]["sft"] >= 1
            destination = case._path_root / "dataset"
            published = {path.name: path.read_bytes() for path in destination.iterdir()}
            change(case)
            try:
                second = _export(case, "name")
            except exporter.TrainingExportError as exc:
                assert "already bound to different export inputs" in str(exc), str(exc)
            else:
                raise AssertionError(
                    "name accepted twice: selection_sha256 equal="
                    f"{first['selection_sha256'] == second['selection_sha256']}, "
                    "sft_sha256 equal="
                    f"{first['sft_sha256'] == second['sft_sha256']}")
            assert {path.name: path.read_bytes() for path in destination.iterdir()} == published


def test_second_memory_of_a_capture_is_checked():
    with _case() as case:
        case.conn.execute(
            "INSERT INTO memory (id, namespace, type, content, ingestion_ts, "
            "trust_score, applied_count, violated_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("mem-1b", "project:demo", "fact", "Check the target first",
             "2026-01-01T00:00:00Z", 1.0, 3, 0),
        )
        case.conn.execute(
            "INSERT INTO episode_memory (episode_id, memory_id) VALUES ('episode-1', 'mem-1b')")
        case.conn.execute(
            "INSERT INTO memory_evidence (memory_id, evidence_id) VALUES ('mem-1b', 'ev-1')")
        case.conn.execute(
            "UPDATE training_capture_completion SET associated_memory_ids_json=? "
            "WHERE capture_id='cap-1'", (json.dumps(["mem-1", "mem-1b"]),))
        case.conn.commit()
        first = _export(case, "pair")
        # The two captures have the same text, so one is dropped as a duplicate.
        assert first["excluded_counts"] == {"exact_duplicate": 1}, first
        case.conn.execute("UPDATE memory SET taint='untrusted_web' WHERE id='mem-1b'")
        case.conn.commit()
        with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "retry with a new snapshot_id"):
            _export(case, "pair")
        second = _export(case, "pair-2")
        assert second["excluded_counts"].get("taint", 0) == 1, second


def test_change_of_reason_changes_the_hash():
    with _case() as case:
        _add_label(case)
        first = _export(case, "reason")
        assert first["excluded_counts"].get("taint", 0) == 1, first
        _pass_expiry(case)
        with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "already bound to different export inputs"):
            _export(case, "reason")


def _make_preference_pair(case):
    """Make mem-1 a reviewer-accepted correction of mem-0."""
    # A correction closeout is exportable only with correction evidence.
    case.conn.execute("UPDATE evidence SET kind='correction' WHERE id='ev-1'")
    case.conn.execute(
        "INSERT INTO memory (id, namespace, type, content, ingestion_ts, supersede_reason) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("mem-0", "project:demo", "fact", "Use the old deploy command",
         "2025-01-01T00:00:00Z", "explicit correction"),
    )
    case.conn.execute("UPDATE memory SET update_of='mem-0' WHERE id='mem-1'")
    case.conn.execute(
        "UPDATE training_capture_completion SET outcome_kind='reviewer_acceptance', "
        "outcome_value='accepted', reviewer_id='reviewer-1', reviewer_confirmed=1, "
        "correction_closeout=1 WHERE capture_id='cap-1'")
    case.conn.execute(
        "INSERT INTO training_capture_review "
        "(capture_id, completion_evidence_id, reviewer_id, reviewed_at) "
        "VALUES ('cap-1', 'ev-1', 'reviewer-1', '2026-01-01T00:00:01Z')")
    case.conn.commit()


@contextmanager
def _expiry_passes_after_load(case):
    """Let mem-1 expire after the captures load and before each is checked."""
    original = exporter._load_snapshot_rows

    def load_then_expire(*args, **kwargs):
        result = original(*args, **kwargs)
        _pass_expiry(case)
        return result

    with patch.object(exporter, "_load_snapshot_rows", side_effect=load_then_expire):
        yield


def _selected(rows):
    return {memory_id for row in rows for memory_id in row["source_memory_ids"]}


def test_standalone_builds_check_each_memory_with_the_live_clock():
    for build in (exporter.build_sft_rows, exporter.build_preference_rows):
        for expires in (False, True):
            with _case() as case:
                _make_preference_pair(case)
                kwargs = {"namespace": "project:demo", "snapshot_id": "standalone",
                          "reviewer_confirmed": True}
                if expires:
                    with _expiry_passes_after_load(case):
                        rows = build(case.conn, **kwargs)
                else:
                    rows = build(case.conn, **kwargs)
                assert ("mem-1" in _selected(rows)) is not expires, (build.__name__, rows)


def test_export_uses_one_time_for_both_selection_passes():
    built = {}

    def record(name):
        original = getattr(exporter, name)

        def run(*args, **kwargs):
            built[name] = original(*args, **kwargs)
            return built[name]

        return patch.object(exporter, name, side_effect=run)

    with _case() as case:
        _make_preference_pair(case)
        with _expiry_passes_after_load(case), record("_build_rows"), \
                record("_build_preference_rows"):
            with unittest.TestCase().assertRaisesRegex(
                    exporter.TrainingExportError, "changed during export"):
                _export(case, "one-time")
        assert "mem-1" in _selected(built["_build_rows"][0])
        assert "mem-1" in _selected(built["_build_preference_rows"])


def _stable_selection():
    """Export a fixture whose memories are all eligible, near every boundary."""
    with _case() as case:
        case.conn.execute("UPDATE memory SET taint='untrusted_tool' WHERE id='mem-2'")
        case.conn.execute(
            "INSERT INTO memory (id, namespace, type, content, ingestion_ts, "
            "supersede_reason, superseded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("mem-0", "project:demo", "fact", "Use the old deploy command",
             "2025-01-01T00:00:00Z", "explicit correction", "2026-01-01T00:00:00Z"),
        )
        case.conn.execute("UPDATE memory SET update_of='mem-0' WHERE id='mem-1'")
        case.conn.commit()
        manifest = _export(case, "stable")
        assert manifest["excluded_counts"].get("expired", 0) == 0, manifest
        assert manifest["excluded_counts"].get("taint", 0) == 0, manifest
        return manifest["selection_sha256"]


def test_hash_is_stable():
    assert _stable_selection() == BASE_SELECTION_SHA256


if __name__ == "__main__":
    suite = unittest.TestSuite(unittest.FunctionTestCase(check) for check in (
        test_label_changes_during_export,
        test_expiry_passes_during_export,
        test_expiry_passes_between_selection_and_fingerprint,
        test_change_after_snapshot_binding_stops_publication,
        test_name_is_bound_to_eligibility,
        test_second_memory_of_a_capture_is_checked,
        test_change_of_reason_changes_the_hash,
        test_standalone_builds_check_each_memory_with_the_live_clock,
        test_export_uses_one_time_for_both_selection_passes,
        test_hash_is_stable,
    ))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
