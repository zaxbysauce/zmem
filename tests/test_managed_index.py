import _store_guard  # noqa: F401

import builtins
from importlib.util import find_spec
import sqlite3
import struct
from contextlib import closing, contextmanager
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))

from storelib.managed_index import ManagedIndexError, rebuild, require_space, space_marker
from storelib.rekey import load_vec_extension
from storelib.schema import _load_vec, _vec0_create_sql


OLD = "legacy-test"
SPACE = "zmem-space-v1:" + "a" * 64
FOREIGN = "zmem-space-v1:" + "b" * 64
VECTOR = struct.pack("<2f", 1.0, 0.0)


@pytest.fixture
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "managed.sqlite")
    conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE memory (
            id TEXT PRIMARY KEY, content TEXT NOT NULL, embedding BLOB,
            embedding_model TEXT, embedded_at TEXT, superseded_at TEXT
        );
    """)
    conn.executemany(
        "INSERT INTO memory VALUES (?, ?, ?, ?, ?, ?)",
        [("a", "live alpha", VECTOR, OLD, "old", None),
         ("b", "live beta", VECTOR, OLD, "old", None),
         ("r", "retired", VECTOR, OLD, "old", "retired")],
    )
    conn.commit()
    yield conn
    conn.close()


def _bump(conn):
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('test_generation', 'advanced')")


def _rebuild(conn, embed_batch, *, managed=True, dry_run=False, batch_size=1):
    return rebuild(
        conn, target_dim=2, marker=SPACE if managed else OLD, managed=managed,
        embed_batch=embed_batch, bump_generation=_bump, vec_create_sql=_vec0_create_sql,
        batch_size=batch_size, dry_run=dry_run, profile="managed" if managed else "minilm",
    )


def test_same_dimension_foreign_write_refused_and_rollback_is_explicit(db):
    require_space(db, None)
    with pytest.raises(ManagedIndexError):
        require_space(db, SPACE)
    before = db.execute("SELECT * FROM memory ORDER BY id").fetchall()
    assert _rebuild(db, lambda _: pytest.fail("dry run requested inference"), dry_run=True) == 2
    assert db.execute("SELECT * FROM memory ORDER BY id").fetchall() == before
    assert _rebuild(db, lambda items: [VECTOR for _ in items]) == 2
    assert space_marker(db) == SPACE
    assert db.execute("SELECT value FROM meta WHERE key='embedding_profile'").fetchone()[0] == "managed"
    require_space(db, SPACE)
    with pytest.raises(ManagedIndexError):
        require_space(db, None)
    with pytest.raises(sqlite3.IntegrityError, match="managed embedding space mismatch"):
        db.execute("UPDATE memory SET embedding_model=? WHERE id='a'", (FOREIGN,))
    db.rollback()
    assert db.execute("SELECT embedding FROM memory WHERE id='r'").fetchone()[0] is None
    assert _rebuild(db, lambda items: [VECTOR for _ in items], managed=False) == 2
    assert space_marker(db) is None
    assert db.execute("SELECT value FROM meta WHERE key='embedding_profile'").fetchone()[0] == "minilm"
    assert db.execute("SELECT embedding_model FROM memory WHERE id='a'").fetchone()[0] == OLD
    db.execute("UPDATE memory SET embedding_model=? WHERE id='a'", (FOREIGN,))


@pytest.mark.parametrize(("row_limit", "byte_limit"), [(2, 1024), (32, 32)])
def test_rebuild_spans_staging_limits(db, monkeypatch, row_limit, byte_limit):
    from storelib import managed_index

    # Each row fits. Together they exceed the active row or byte limit.
    db.executemany(
        "INSERT INTO memory(id, content) VALUES (?, ?)",
        [("c", "雪" * 6), ("d", "δ" * 8), ("e", "last")],
    )
    db.commit()
    sources = db.execute(
        "SELECT id, content FROM memory WHERE superseded_at IS NULL ORDER BY id"
    ).fetchall()
    source_bytes = {
        content: len(ident.encode()) + len(content.encode()) + len(VECTOR)
        for ident, content in sources
    }
    monkeypatch.setattr(managed_index, "MAX_ROWS", row_limit)
    monkeypatch.setattr(managed_index, "MAX_STAGE_BYTES", byte_limit)
    before = db.execute("SELECT * FROM memory ORDER BY id").fetchall()
    assert _rebuild(db, lambda _: pytest.fail("dry run requested inference"),
                    batch_size=2, dry_run=True) == len(sources)
    assert db.execute("SELECT * FROM memory ORDER BY id").fetchall() == before
    assert db.execute("SELECT * FROM meta").fetchall() == []

    seen = []
    vectors = {content: struct.pack("<2f", i, 1.0) for i, (_, content) in enumerate(sources)}

    def embed(items):
        assert not db.in_transaction
        assert 0 < len(items) <= row_limit
        assert sum(source_bytes[item] for item in items) <= byte_limit
        seen.extend(items)
        return [vectors[item] for item in items]

    assert _rebuild(db, embed, batch_size=32) == len(sources)
    assert seen == [content for _, content in sources]
    assert db.execute(
        "SELECT id, embedding, embedding_model FROM memory WHERE superseded_at IS NULL ORDER BY id"
    ).fetchall() == [(ident, vectors[content], SPACE) for ident, content in sources]
    assert space_marker(db) == SPACE


def test_failed_second_batch_preserves_previous_space(db, monkeypatch):
    from storelib import managed_index

    monkeypatch.setattr(managed_index, "MAX_ROWS", 1)
    before = db.execute("SELECT * FROM memory ORDER BY id").fetchall()
    calls = []

    def embed(items):
        assert not db.in_transaction
        calls.extend(items)
        return [struct.pack("<2f", 0.0, 1.0)] if len(calls) == 1 else []

    with pytest.raises(ManagedIndexError, match="incomplete batch"):
        _rebuild(db, embed)
    assert calls == ["live alpha", "live beta"]
    assert db.execute("SELECT * FROM meta").fetchall() == []
    assert space_marker(db) is None
    assert db.execute("SELECT * FROM memory ORDER BY id").fetchall() == before


def test_source_edit_during_inference_refuses_swap(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]

    def embed(items):
        assert not db.in_transaction
        with sqlite3.connect(path) as writer:
            writer.execute("UPDATE memory SET content='changed' WHERE id='b'")
        return [VECTOR for _ in items]

    with pytest.raises(ManagedIndexError, match="source changed"):
        _rebuild(db, embed)
    assert space_marker(db) is None
    assert db.execute("SELECT embedding_model FROM memory WHERE id='a'").fetchone()[0] == OLD


def test_source_retirement_after_staging_refuses_swap(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]

    def embed(items):
        assert items == ["live alpha", "live beta"]
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("UPDATE memory SET superseded_at='concurrent' WHERE id='b'")
        return [VECTOR for _ in items]

    with pytest.raises(ManagedIndexError, match="source changed"):
        _rebuild(db, embed, batch_size=2)
    assert space_marker(db) is None
    assert db.execute("SELECT id, embedding_model, superseded_at FROM memory ORDER BY id").fetchall() == [
        ("a", OLD, None), ("b", OLD, "concurrent"), ("r", OLD, "retired"),
    ]


@pytest.mark.parametrize("loader", [_load_vec, load_vec_extension])
def test_native_vector_loader_uses_package_path_without_import(loader, monkeypatch, tmp_path):
    package = tmp_path / "sqlite_vec"
    package.mkdir()
    (package / "__init__.py").write_text(
        "raise AssertionError('the sqlite_vec wrapper must not be imported')\n",
        encoding="utf-8",
    )
    monkeypatch.delitem(sys.modules, "sqlite_vec", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    conn = MagicMock(spec=sqlite3.Connection)

    loader(conn)

    assert conn.mock_calls == [
        call.enable_load_extension(True),
        call.load_extension(str(package / "vec0")),
        call.enable_load_extension(False),
    ]


def test_native_vector_loader_reports_missing_wheel(monkeypatch):
    from storelib import schema
    from storelib.rekey import load_vec_extension_if_available

    monkeypatch.setattr(schema, "find_spec", lambda _name: None)
    conn = MagicMock(spec=sqlite3.Connection)
    with pytest.raises(ImportError, match="sqlite-vec package"):
        _load_vec(conn)
    assert load_vec_extension_if_available(conn) is False
    assert not conn.mock_calls


@pytest.mark.parametrize("origin", [None, "sqlite_vec.py"])
def test_native_vector_loader_refuses_discovered_incomplete_package(monkeypatch, origin):
    from storelib import schema
    from storelib.rekey import load_vec_extension_if_available

    incomplete = SimpleNamespace(origin=origin, submodule_search_locations=None)
    monkeypatch.setattr(schema, "find_spec", lambda _name: incomplete)
    conn = MagicMock(spec=sqlite3.Connection)

    with pytest.raises(RuntimeError, match="no loadable wheel location"):
        load_vec_extension_if_available(conn)

    assert not conn.mock_calls


def test_native_vector_loader_disables_extension_loading_on_failure(monkeypatch, tmp_path):
    from storelib import schema
    from storelib.rekey import load_vec_extension_if_available

    monkeypatch.setattr(schema, "find_spec", lambda _name: SimpleNamespace(origin=str(tmp_path / "__init__.py"), submodule_search_locations=[str(tmp_path)]))
    conn = MagicMock(spec=sqlite3.Connection)
    conn.load_extension.side_effect = sqlite3.OperationalError("broken wheel")

    with pytest.raises(RuntimeError, match="broken wheel"):
        load_vec_extension_if_available(conn)

    assert conn.mock_calls == [
        call.enable_load_extension(True),
        call.load_extension(str(tmp_path / "vec0")),
        call.enable_load_extension(False),
    ]


@pytest.mark.parametrize("loader", [_load_vec, load_vec_extension])
def test_native_vector_loader_does_not_import_the_python_wrapper(loader, monkeypatch):
    if find_spec("sqlite_vec") is None:
        pytest.skip("sqlite-vec extension wheel is not installed")
    original_import = builtins.__import__

    def check_import(name, *args, **kwargs):
        assert name != "sqlite_vec", "loading vec0 imported the NumPy-dependent wrapper"
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check_import)
    with closing(sqlite3.connect(":memory:")) as conn:
        loader(conn)
        conn.execute(_vec0_create_sql(2))
        conn.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, 'first')", (VECTOR,))
        assert conn.execute(
            "SELECT memory_id, distance FROM memory_vec "
            "WHERE embedding MATCH ? AND k = 1 ORDER BY distance", (VECTOR,),
        ).fetchone() == ("first", 0.0)


def test_native_mirror_contains_only_exact_live_rows(db):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    db.execute(_vec0_create_sql(2))
    db.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, 'r')", (VECTOR,))
    db.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, 'orphan')", (VECTOR,))
    db.commit()
    assert _rebuild(db, lambda items: [VECTOR for _ in items]) == 2
    assert db.execute("SELECT memory_id, embedding FROM memory_vec ORDER BY memory_id").fetchall() == [
        ("a", VECTOR), ("b", VECTOR),
    ]


def test_update_prepares_managed_embedding_before_taking_write_lock(tmp_path, monkeypatch):
    import managed_provider
    from storelib import schema, write

    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "fake")
    with closing(sqlite3.connect(tmp_path / "update.sqlite")) as conn:
        conn.row_factory = sqlite3.Row
        schema.init_db(conn)
        schema.migrate(conn)
        mid = write.add_memory(conn, namespace="project:managed-test", type_="fact",
                               content="original shipment", signal="test")
        _rebuild(conn, lambda items: [VECTOR for _ in items])

        provider = SimpleNamespace(space=SimpleNamespace(marker=SPACE),
                                   backend=SimpleNamespace(device="remote"), fallback=None)

        def embed(selected, kind, inputs):
            assert not conn.in_transaction
            assert selected is provider
            assert kind == "document"
            assert inputs == ["replacement shipment"]
            return [[1.0, 0.0]]

        monkeypatch.setenv("ZMEM_EMBED_PROFILE", "managed")
        monkeypatch.setattr(schema._profiles, "embedding_model_name", lambda *_: SPACE)
        monkeypatch.setattr(schema._profiles, "resolve_active_profile", lambda: "managed")
        monkeypatch.setattr(managed_provider, "selected_embedding", lambda: provider)
        monkeypatch.setattr(managed_provider, "run", embed)
        replacement, created = write.update_memory(conn, mid=mid, content="replacement shipment",
                                                    skip_dedup=True)
        assert created
        row = conn.execute("SELECT embedding, embedding_model FROM memory WHERE id=?", (replacement,)).fetchone()
        assert tuple(row) == (VECTOR, SPACE)


def test_managed_prepared_vector_refuses_replaced_provider_in_same_space(db, monkeypatch):
    import managed_provider
    from storelib import prepared_embedding as staging

    _rebuild(db, lambda items: [VECTOR for _ in items])
    space = SimpleNamespace(marker=SPACE)
    first = SimpleNamespace(space=space, backend=SimpleNamespace(device="remote"),
                            fallback=SimpleNamespace(device="cpu"))
    lease_held = False

    @contextmanager
    def lease():
        nonlocal lease_held
        assert not db.in_transaction
        lease_held = True
        try:
            yield
        finally:
            lease_held = False

    def run(*_):
        assert lease_held
        return [[1.0, 0.0]]

    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "managed")
    monkeypatch.setattr(managed_provider, "selected_embedding", lambda: first)
    monkeypatch.setattr(managed_provider, "run", run)
    monkeypatch.setattr(staging, "_LocalInferenceLease", lease)
    prepared = staging.prepare_embedding(db, "live alpha")
    assert not lease_held
    assert prepared.vector_for("live alpha", conn=db) == VECTOR
    replacement = SimpleNamespace(space=space, backend=SimpleNamespace(device="gpu"), fallback=None)
    monkeypatch.setattr(managed_provider, "selected_embedding", lambda: replacement)
    with pytest.raises(staging.StalePreparedEmbedding):
        prepared.vector_for("live alpha", conn=db)


def test_rebuild_pins_provider_across_batches(db, monkeypatch):
    import managed_provider
    from storelib import recall

    first = SimpleNamespace(space=SimpleNamespace(dimensions=2, marker=SPACE),
                            backend=SimpleNamespace(device="cpu"))
    replacement = SimpleNamespace(space=SimpleNamespace(dimensions=2, marker=FOREIGN))
    current = first
    calls = []

    def run(provider, kind, items):
        nonlocal current
        assert kind == "document"
        calls.append(provider)
        current = replacement
        return [[1.0, 0.0] for _ in items]

    monkeypatch.setattr(recall._profiles, "resolve_active_profile", lambda: "managed")
    monkeypatch.setattr(recall._profiles, "is_valid_profile", lambda name: name == "managed")
    monkeypatch.setattr(managed_provider, "selected_embedding", lambda: current)
    monkeypatch.setattr(managed_provider, "run", run)
    assert recall.reembed_embeddings(db, profile="managed", rebuild_all=True, confirm=True, batch=1) == 0
    assert len(calls) == 2 and all(provider is first for provider in calls)
    assert space_marker(db) == SPACE


@pytest.mark.parametrize(("device", "expected"), [("cpu", 16), ("remote", 4)])
def test_rebuild_batch_limit_follows_primary_backend(db, monkeypatch, device, expected):
    import managed_provider
    from storelib import managed_index, recall

    provider = SimpleNamespace(space=SimpleNamespace(dimensions=2, marker=SPACE),
                               backend=SimpleNamespace(device=device))
    observed = []
    monkeypatch.setattr(recall._profiles, "resolve_active_profile", lambda: "managed")
    monkeypatch.setattr(recall._profiles, "is_valid_profile", lambda name: name == "managed")
    monkeypatch.setattr(managed_provider, "selected_embedding", lambda: provider)
    monkeypatch.setattr(managed_index, "rebuild", lambda *args, **kwargs: observed.append(kwargs["batch_size"]) or 0)
    assert recall.reembed_embeddings(db, profile="managed", rebuild_all=True, confirm=True) == 0
    assert observed == [expected]


def test_rebuild_accepts_a_live_memory_above_the_provider_character_limit(db, monkeypatch):
    import managed_provider
    from storelib import recall

    content = "x" * 20_000
    db.execute("UPDATE memory SET content=? WHERE id='b'", (content,))
    db.commit()
    provider = SimpleNamespace(space=SimpleNamespace(
        dimensions=2, marker=SPACE, document_instruction="document: ",
    ), backend=SimpleNamespace(device="remote"))
    encoded = []

    def run(selected, kind, items):
        assert selected is provider
        encoded.extend(managed_provider._inputs(selected.space, kind, items))
        return [[1.0, 0.0] for _ in items]

    monkeypatch.setattr(recall._profiles, "resolve_active_profile", lambda: "managed")
    monkeypatch.setattr(recall._profiles, "is_valid_profile", lambda name: name == "managed")
    monkeypatch.setattr(managed_provider, "selected_embedding", lambda: provider)
    monkeypatch.setattr(managed_provider, "run", run)
    assert recall.reembed_embeddings(db, profile="managed", rebuild_all=True, confirm=True) == 0
    assert encoded[-1] == "document: " + content[:managed_provider.MAX_INPUT]
    assert db.execute("SELECT content, embedding_model FROM memory WHERE id='b'").fetchone() == (content, SPACE)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", *sys.argv[1:]]))
