"""Acceptance checks for issue #702 (AC1-AC3) â€” hub per-op namespace refusal.

AC1/AC2 are RED at base, GREEN after the fix: at base the hub's apply_ops
pre-guard returns a whole-batch ``{"ok": false, "error": "namespace_not_allowed", ...}``
with no receipts when one op's effective namespace is out of the caller's
allow-list (mcp_server.py apply_ops pre-guard); after the fix one refused op
becomes one refused receipt and the allowed ops still commit, in BOTH principal
map mode and scoped legacy token file mode.
AC3 is PRESERVING: GREEN at base and at head â€” an op naming an out-of-scope
namespace never stores anything for it and the response never reveals whether
equal content exists there (the namespace check stays ahead of any replay
lookup).

Drives the REAL hub tool function via minimal pure-Python stand-ins for the
absent ``mcp`` SDK (the audited approach: tool functions, map resolution,
engine, store all real; only the SDK shell is stubbed). Runs under pytest and
standalone (CI convention): ``python -X utf8 -m pytest -q
tests/test_a12_queue_denied_op.py`` or ``python tests/test_a12_queue_denied_op.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
SERVER_DIR = REPO_ROOT / "hermes-plugin" / "server"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_PIN_KEYS = (
    "ZMEM_HOME", "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_INJECT",
    "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_TOKENS_FILE",
    "ZMEM_MCP_URL", "ZMEM_REMOTE_URL", "ZMEM_NAMESPACE",
)

_ALLOWED_NS = "project:a12-allowed-ns"
_FOREIGN_NS = "project:a12-foreign-ns"

# PC-1 seam: the authenticated request context. Map mode installs an
# AccessToken whose client_id names the map entry; scoped legacy installs a
# non-None token so current_principal() returns the startup scoped principal.
_AUTH_CONTEXT = {}


def _install_mcp_stubs():
    """Minimal pure-Python stand-ins for the absent mcp SDK: module import
    and tool registration work; FastMCP.tool() records real tool functions
    for direct dispatch. Only the SDK shell is stubbed."""
    mcp = types.ModuleType("mcp")
    server = types.ModuleType("mcp.server")
    auth_pkg = types.ModuleType("mcp.server.auth")
    provider = types.ModuleType("mcp.server.auth.provider")
    settings = types.ModuleType("mcp.server.auth.settings")
    middleware = types.ModuleType("mcp.server.auth.middleware")
    auth_context = types.ModuleType("mcp.server.auth.middleware.auth_context")
    fastmcp = types.ModuleType("mcp.server.fastmcp")
    types_mod = types.ModuleType("mcp.types")

    class AccessToken:
        def __init__(self, token="", client_id="", scopes=None,
                     expires_at=None, **kw):
            self.token = token
            self.client_id = client_id
            self.scopes = scopes if scopes is not None else []
            self.expires_at = expires_at

    class TokenVerifier:
        def __init__(self, **kw):
            pass

    class AuthSettings:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def get_access_token():
        # Authenticated-context seam (PC-1): tests install a real AccessToken
        # here so the AUTHENTICATED branch (mcp_server.py:4694-4731) runs,
        # exactly like production MCP requests; no test drives the
        # no-auth-context fallback anymore.
        tok = _AUTH_CONTEXT.get("token")
        if tok is None:
            raise RuntimeError("no auth context installed")
        return tok

    class FastMCP:
        def __init__(self, *a, **kw):
            self._tools = {}

        def tool(self, *a, **k):
            def deco(fn):
                self._tools[fn.__name__] = fn
                return fn
            return deco

    class CallToolResult:
        def __init__(self, *a, **k):
            pass

    class TextContent:
        def __init__(self, *a, **k):
            pass

    provider.AccessToken = AccessToken
    provider.TokenVerifier = TokenVerifier
    settings.AuthSettings = AuthSettings
    auth_context.get_access_token = get_access_token
    fastmcp.FastMCP = FastMCP
    types_mod.CallToolResult = CallToolResult
    types_mod.TextContent = TextContent
    mcp.server = server
    server.auth = auth_pkg
    auth_pkg.provider = provider
    auth_pkg.settings = settings
    auth_pkg.middleware = middleware
    middleware.auth_context = auth_context
    server.fastmcp = fastmcp
    mcp.types = types_mod
    sys.modules.update({
        "mcp": mcp, "mcp.server": server, "mcp.server.auth": auth_pkg,
        "mcp.server.auth.provider": provider,
        "mcp.server.auth.settings": settings,
        "mcp.server.auth.middleware": middleware,
        "mcp.server.auth.middleware.auth_context": auth_context,
        "mcp.server.fastmcp": fastmcp, "mcp.types": types_mod,
    })


_install_mcp_stubs()


def _load_server(unique):
    spec = importlib.util.spec_from_file_location(
        unique, SERVER_DIR / "mcp_server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique] = mod
    spec.loader.exec_module(mod)
    return mod


class _HubGuardBase(unittest.TestCase):
    """Per-test scratch store + hub fixture (map mode or scoped legacy)."""

    maxDiff = None

    def _pin(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a12-denied-")
        self._saved = {k: os.environ.get(k) for k in _PIN_KEYS}
        for k in _PIN_KEYS:
            os.environ.pop(k, None)
        os.environ.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(self._tmp, "store.sqlite"),
            "ZMEM_DATA": self._tmp,
            "ZMEM_MODELS_DIR": os.path.join(self._tmp, "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })

    def _restore(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)

    def tearDown(self):
        _AUTH_CONTEXT.clear()

    def _auth_token(self):
        """A real AccessToken for the authenticated branch (PC-1)."""
        provider = sys.modules["mcp.server.auth.provider"]
        return provider.AccessToken(token="a12-context-token",
                                    client_id="a12-probe-machine")

    def _write_map(self):
        token = uuid.uuid4().hex
        map_path = Path(self._tmp) / "principals.json"
        map_path.write_text(json.dumps({token: {
            "principal": "a12-probe-machine",
            "namespaces": [_ALLOWED_NS],
            "host": "a12-host",
            "harness": "codex",
        }}), encoding="utf-8")
        os.chmod(map_path, 0o600)
        os.environ["ZMEM_MCP_TOKENS_FILE"] = str(map_path)
        return map_path

    def _write_scoped_token_file(self):
        token_file = Path(self._tmp) / "scoped-token.json"
        token_file.write_text(json.dumps({
            "token": "a12-scoped-legacy-token",
            "namespaces": [_ALLOWED_NS],
        }), encoding="utf-8")
        os.chmod(token_file, 0o600)
        os.environ["ZMEM_MCP_TOKEN_FILE"] = str(token_file)
        return token_file

    def _build(self, tag):
        mod = _load_under = None  # noqa: F841 - clarity only
        spec = importlib.util.spec_from_file_location(
            f"zmem_a12_server_{tag}_{uuid.uuid4().hex[:8]}",
            SERVER_DIR / "mcp_server.py")
        mcp = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mcp
        spec.loader.exec_module(mcp)
        server = mcp.build_server(host="127.0.0.1", port=0, use_tls=False)
        return server._tools["apply_ops"]

    def _batch(self):
        return [
            {"op_id": uuid.uuid4().hex, "op": "capture",
             "args": {"content": "a12 foreign probe", "namespace": _FOREIGN_NS,
                      "capture_mode": "auto", "type": "fact", "signal": "user",
                      "confidence": 0.5, "source_ref": "session:a12probe"},
             "depends_on": None, "client_seq": 1},
            {"op_id": uuid.uuid4().hex, "op": "add",
             "args": {"content": "a12 allowed probe one",
                      "namespace": _ALLOWED_NS, "type": "fact"},
             "depends_on": None, "client_seq": 2},
            {"op_id": uuid.uuid4().hex, "op": "add",
             "args": {"content": "a12 allowed probe two",
                      "namespace": _ALLOWED_NS, "type": "fact"},
             "depends_on": None, "client_seq": 3},
        ]

    def _foreign_rows(self):
        store = os.environ["ZMEM_STORE"]
        if not os.path.exists(store):
            return 0  # nothing stored at all
        conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM memory WHERE content LIKE ?",
                ("a12 foreign probe%",)).fetchone()[0]
        finally:
            conn.close()

    def _committed_for(self, payload, op_id):
        receipts = payload.get("receipts") or []
        for r in receipts:
            if r.get("op_id") == op_id:
                return r
        return None


class MapModeDeniesPerOpTest(_HubGuardBase):
    """AC1 (issue #702): map mode â€” one out-of-scope op is refused alone."""

    def test_map_mode_denies_per_op(self):
        self._pin()
        try:
            self._write_map()
            _AUTH_CONTEXT["token"] = self._auth_token()
            apply_ops = self._build("map")
            batch = self._batch()
            payload = asyncio.run(apply_ops(
                ops=batch, principal="a12-probe-machine", deadline_ms=30000))
            foreign = batch[0]
            receipt = self._committed_for(payload, foreign["op_id"])
            if receipt is None:
                self.fail(
                    "hub refused the whole batch with no per-op receipt: "
                    f"ok={payload.get('ok')} error={payload.get('error')} "
                    "(AC1: one refused op must become ONE refused receipt and "
                    "the allowed ops must still commit)")
            self.assertEqual(receipt.get("status"), "rejected", payload)
            self.assertEqual(receipt.get("error"), "namespace_not_allowed",
                             payload)
            self.assertIn(payload.get("ok"), (True,), payload)
            self.assertEqual(len(payload.get("receipts") or []), 3, payload)
            allowed_one = self._committed_for(payload, batch[1]["op_id"])
            allowed_two = self._committed_for(payload, batch[2]["op_id"])
            self.assertEqual(
                (allowed_one or {}).get("status"), "committed", payload)
            self.assertEqual(
                (allowed_two or {}).get("status"), "committed", payload)
            self.assertEqual(self._foreign_rows(), 0,
                             "the out-of-scope op stored nothing")

            # IR-1 (implementation review r1 survivor #1): the ALL-DENIED
            # batch — EVERY op is out of scope. The hub must still return
            # the ok:True envelope with one refused receipt per op (the
            # ``if not allowed_ops`` early return) and must never fall
            # through to the engine with zero routable ops: that changes
            # the response shape (the empty-payload engine call fails) and
            # would drop the per-op refusals the client's flush needs.
            all_denied = [
                {"op_id": uuid.uuid4().hex, "op": "capture",
                 "args": {"content": "a12 foreign probe all-denied one",
                          "namespace": _FOREIGN_NS, "capture_mode": "auto",
                          "type": "fact", "signal": "user",
                          "confidence": 0.5,
                          "source_ref": "session:a12probe"},
                 "depends_on": None, "client_seq": 1},
                {"op_id": uuid.uuid4().hex, "op": "add",
                 "args": {"content": "a12 foreign probe all-denied two",
                          "namespace": _FOREIGN_NS, "type": "fact"},
                 "depends_on": None, "client_seq": 2},
            ]
            all_denied_payload = asyncio.run(apply_ops(
                ops=all_denied, principal="a12-probe-machine",
                deadline_ms=30000))
            if not all_denied_payload.get("ok"):
                self.fail(
                    "hub refused an ALL-denied batch whole with no per-op "
                    f"receipts: ok={all_denied_payload.get('ok')} "
                    f"error={all_denied_payload.get('error')} (every op "
                    "out of scope must still yield one refused receipt "
                    "per op, not a receipt-less whole-batch refusal)")
            denied_receipts = all_denied_payload.get("receipts") or []
            self.assertEqual(len(denied_receipts), 2, all_denied_payload)
            self.assertEqual(
                {r.get("op_id") for r in denied_receipts},
                {all_denied[0]["op_id"], all_denied[1]["op_id"]},
                all_denied_payload)
            for r in denied_receipts:
                self.assertEqual(r.get("status"), "rejected",
                                 all_denied_payload)
                self.assertEqual(r.get("error"), "namespace_not_allowed",
                                 all_denied_payload)
                self.assertFalse(
                    r.get("canonical_id"),
                    "a denied receipt must not reveal a canonical id: "
                    f"{r}")
            self.assertEqual(
                self._foreign_rows(), 0,
                "an ALL-denied batch stores nothing for the foreign "
                "namespace")

            # IR-2 (implementation review r1 survivor #2): FAILURE-SHAPE
            # PURITY. Denied receipts ride ONLY ok:True envelopes — a
            # store_failure envelope from the engine seam must come back
            # UNCHANGED with NO receipts key (the client resends the whole
            # batch on a failure; a denied receipt riding it would mark
            # ops against a transport that may have committed nothing).
            # Only the engine seam is mocked; the guard and the merge are
            # real code.
            purity_mod = _load_server(
                f"zmem_a12_purity_{uuid.uuid4().hex[:8]}")
            purity_server = purity_mod.build_server(
                host="127.0.0.1", port=0, use_tls=False)
            guarded_ops = purity_server._tools["apply_ops"]
            engine_stub = mock.AsyncMock(return_value={
                "ok": False, "error": "store_failure",
                "detail": "injected"})
            with mock.patch.object(purity_mod, "_run_store_async",
                                   engine_stub):
                failure_payload = asyncio.run(guarded_ops(
                    ops=self._batch(), principal="a12-probe-machine",
                    deadline_ms=30000))
            self.assertIs(failure_payload.get("ok"), False, failure_payload)
            self.assertEqual(failure_payload.get("error"), "store_failure",
                             failure_payload)
            self.assertNotIn(
                "receipts", failure_payload,
                "denied receipts must never ride a store_failure failure "
                f"envelope: {failure_payload}")
        finally:
            self._restore()


class ScopedFileDeniesPerOpTest(_HubGuardBase):
    """AC2 (issue #702): scoped legacy token file â€” same per-op refusal."""

    def test_scoped_file_denies_per_op(self):
        self._pin()
        try:
            self._write_scoped_token_file()
            _AUTH_CONTEXT["token"] = self._auth_token()
            apply_ops = self._build("scoped")
            batch = self._batch()
            payload = asyncio.run(apply_ops(
                ops=batch, principal="", deadline_ms=30000))
            # PC-2: full AC1 parity — envelope, both allowed commits, one
            # rejected foreign op, and zero foreign storage.
            if not payload.get("ok"):
                self.fail(
                    "hub refused the whole batch with no per-op receipt "
                    "(scoped legacy token file, authenticated context): "
                    f"ok={payload.get('ok')} error={payload.get('error')} "
                    "(AC2: one refused op must become ONE refused receipt)")
            receipts = payload.get("receipts") or []
            self.assertEqual(len(receipts), 3, payload)
            foreign = self._committed_for(payload, batch[0]["op_id"])
            self.assertIsNotNone(foreign, payload)
            self.assertEqual(foreign.get("status"), "rejected", payload)
            self.assertEqual(foreign.get("error"), "namespace_not_allowed",
                             payload)
            self.assertEqual(self._committed_for(
                payload, batch[1]["op_id"]).get("status"), "committed",
                "the FIRST allowed op must still commit (AC2 parity)")
            self.assertEqual(self._committed_for(
                payload, batch[2]["op_id"]).get("status"), "committed",
                "the SECOND allowed op must still commit (AC2 parity)")
            self.assertEqual(self._foreign_rows(), 0,
                             "the out-of-scope op stored nothing (AC2)")
        finally:
            self._restore()


class DeniedOpIsNotAnOracleTest(_HubGuardBase):
    """AC3 (issue #702, PRESERVING): GREEN at base and at head â€” an op
    naming an out-of-scope namespace stores nothing for it and reveals no
    existence information."""

    def test_denied_op_is_not_an_oracle(self):
        self._pin()
        try:
            self._write_map()
            _AUTH_CONTEXT["token"] = self._auth_token()
            apply_ops = self._build("oracle")
            batch = self._batch()
            payload = asyncio.run(apply_ops(
                ops=batch, principal="a12-probe-machine", deadline_ms=30000))
            self.assertEqual(self._foreign_rows(), 0,
                             "an out-of-scope op must never store rows")
            for r in (payload.get("receipts") or []):
                if r.get("op_id") == batch[0]["op_id"]:
                    self.assertNotEqual(
                        r.get("status"), "committed",
                        f"a denied op must never commit: {r}")
                    self.assertFalse(
                        r.get("canonical_id"),
                        "a denied receipt must not reveal a canonical id: "
                        f"{r}")
                    self.assertFalse(
                        r.get("deduped"),
                        "a denied receipt must not reveal replay existence: "
                        f"{r}")
            # PC-9 (implementation review r1): EQUAL-CONTENT controls. The
            # ABSENT leg above ran against an empty foreign namespace. Now
            # seed the SAME content in the foreign namespace DIRECTLY
            # through the engine — an unscoped default principal is the
            # legitimate namespace owner, so bypassing the hub guard is
            # the control's point — then re-run the SAME foreign op
            # through the hub and require the denial to be IDENTICAL: the
            # namespace check must stay ahead of any replay/dedup lookup,
            # so existing equal content must neither change the denial nor
            # leak canonical_id/deduped, and the denied op must not write
            # a second row.
            absent_denial = self._committed_for(payload, batch[0]["op_id"])
            if absent_denial is None:
                self.fail(
                    "the ABSENT leg produced no per-op denial receipt for "
                    f"the foreign op: ok={payload.get('ok')} "
                    f"error={payload.get('error')} (PC-9 identity controls "
                    "need the ABSENT denial receipt to compare against)")
            saved_modules = {k: v for k, v in list(sys.modules.items())
                             if k == "storelib"
                             or k.startswith("storelib.")}
            for k in saved_modules:
                del sys.modules[k]
            try:
                import storelib  # noqa: PLC0415 - fresh, env-pinned load
                import storelib.ops as ops_mod  # noqa: PLC0415
                conn = storelib.connect()
                storelib.init_db(conn)
                storelib.migrate(conn)  # idempotent on the hub's store
                try:
                    seeded = ops_mod.apply_ops(conn, [{
                        "op_id": uuid.uuid4().hex, "op": "capture",
                        "args": {"content": "a12 foreign probe",
                                 "namespace": _FOREIGN_NS,
                                 "type": "fact"},
                    }])
                finally:
                    conn.close()
            finally:
                for k in [k for k in list(sys.modules)
                          if k == "storelib" or k.startswith("storelib.")]:
                    del sys.modules[k]
                sys.modules.update(saved_modules)
            seed_receipts = seeded.get("receipts") or []
            self.assertEqual(len(seed_receipts), 1, seeded)
            self.assertEqual(seed_receipts[0].get("status"), "committed",
                             seeded)
            self.assertEqual(
                self._foreign_rows(), 1,
                "the engine seed must create exactly one foreign row (the "
                "PRESENT control's baseline)")
            present_batch = self._batch()
            present_payload = asyncio.run(apply_ops(
                ops=present_batch, principal="a12-probe-machine",
                deadline_ms=30000))
            present_denial = self._committed_for(
                present_payload, present_batch[0]["op_id"])
            if present_denial is None:
                self.fail(
                    "the hub produced no per-op denial receipt for the "
                    "foreign op even though EQUAL content already exists "
                    f"there: ok={present_payload.get('ok')} "
                    f"error={present_payload.get('error')} (PC-9: the "
                    "denial must stay per-op and identical to the ABSENT "
                    "leg, never an existence oracle)")

            def _sans_op_id(receipt):
                return {k: v for k, v in receipt.items() if k != "op_id"}

            self.assertEqual(
                _sans_op_id(present_denial), _sans_op_id(absent_denial),
                "PC-9: the denial for an op whose EQUAL content already "
                "exists in the foreign namespace must be field-identical "
                "to the ABSENT-leg denial (same status/error, no "
                "canonical_id/deduped disclosure)")
            self.assertEqual(
                self._foreign_rows(), 1,
                "PC-9: the denied op must not write a second foreign row")
        finally:
            self._restore()




class UnstorableIdTest(_HubGuardBase):
    """Issue #768 criterion 7: an ID that is not valid UTF-8 is refused. The
    hub replaced each such character by ``?``, so two IDs became one."""

    def _call(self, apply_ops, *batch):
        payload = asyncio.run(apply_ops(
            ops=list(batch), principal="", deadline_ms=30000))
        self.assertTrue(payload.get("ok"), payload)
        # The MCP SDK writes the answer as UTF-8. A lone surrogate in it would
        # lose every receipt of a batch that is already committed.
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return payload["receipts"]

    def _add(self, op_id, content, namespace=_ALLOWED_NS):
        return {"op_id": op_id, "op": "add", "args": {
            "content": content, "namespace": namespace, "type": "fact"}}

    def _contents(self):
        conn = sqlite3.connect(f"file:{os.environ['ZMEM_STORE']}?mode=ro", uri=True)
        try:
            return {row[0] for row in conn.execute(
                "SELECT content FROM memory WHERE superseded_at IS NULL")}
        finally:
            conn.close()

    def _in_each_mode(self, check):
        for mode, prepare in (("map", self._write_map),
                              ("scoped", self._write_scoped_token_file)):
            with self.subTest(mode=mode):
                self._pin()
                try:
                    prepare()
                    _AUTH_CONTEXT["token"] = self._auth_token()
                    check(self._build("ids_" + mode))
                finally:
                    self._restore()

    def test_an_op_id_that_is_not_utf8_is_refused(self):
        def check(apply_ops):
            receipts = self._call(
                apply_ops, self._add("x\ud800", "a12 first bad id"),
                self._add("good", "a12 good id"),
                self._add("x\ud801", "a12 second bad id"),
                self._add("x\ud802", "a12 foreign bad id", _FOREIGN_NS))
            self.assertEqual(
                [(r["status"], r.get("error")) for r in receipts
                 if r["op_id"] != "good"], [("rejected", "bad_op")] * 3, receipts)
            self.assertEqual(
                self._committed_for({"receipts": receipts}, "good")["status"],
                "committed")
            self.assertEqual(self._contents(), {"a12 good id"})
            # Nothing took the ID that the replacement would have made.
            [receipt] = self._call(apply_ops, self._add("x?", "a12 question mark"))
            self.assertEqual((receipt["op_id"], receipt["status"]),
                             ("x?", "committed"))
            self.assertEqual(self._contents(), {"a12 good id", "a12 question mark"})
        self._in_each_mode(check)

    def test_a_reference_that_is_not_utf8_reaches_no_other_op(self):
        def check(apply_ops):
            dependent = {**self._add("dependent", "a12 dependent"),
                         "depends_on": "x\ud800"}
            targets = [{"op_id": f"target {key}", "op": "supersede",
                        "args": {key: "x\ud800", "reason": "probe"}}
                       for key in ("id_or_dep", "id")]
            receipts = self._call(
                apply_ops, self._add("x?", "a12 the other op"), dependent, *targets)
            self.assertEqual(
                {r["op_id"]: (r["status"], r.get("error")) for r in receipts}, {
                    "x?": ("committed", None),
                    "dependent": ("rejected", "bad_op"),
                    "target id_or_dep": ("rejected", "bad_op"),
                    "target id": ("rejected", "bad_op")})
            self.assertEqual(self._contents(), {"a12 the other op"})
        self._in_each_mode(check)

    def test_a_pointer_identity_that_is_not_utf8_is_refused(self):
        sys.path.insert(0, str(SCRIPTS_DIR))
        from knowledge.documents import version_locator
        digest = "ab12cd34" * 8
        args = {"namespace": _ALLOWED_NS, "target": "notes", "key": "guides/deploy",
                "version": 1, "locator": version_locator("guides/deploy", digest),
                "fullhash": [digest[i:i + 8] for i in range(0, 64, 8)],
                "summary": "a12 pointer", "date": None, "expected_row_id": None}
        fields = ("namespace", "target", "key", "locator", "expected_row_id")

        def check(apply_ops):
            receipts = self._call(apply_ops, *(
                {"op_id": field, "op": "knowledge_link",
                 "args": {**args, field: f"{args[field] or 'row'}\ud800"}}
                for field in fields), self._add("good", "a12 good id"))
            by_id = {r["op_id"]: r for r in receipts}
            self.assertEqual(by_id["good"]["status"], "committed")
            for index, field in enumerate(fields):
                with self.subTest(field=field):
                    self.assertEqual(
                        (by_id[field]["status"], by_id[field]["error"]),
                        ("rejected", "bad_op"))
                    self.assertIn(f"ops[{index}]", by_id[field].get("detail") or "")
            self.assertEqual(self._contents(), {"a12 good id"})
        self._in_each_mode(check)

    def test_the_answer_does_not_repeat_an_op_kind_that_is_not_utf8(self):
        def check(apply_ops):
            # Also when each ID is valid: a later refusal repeats the kind too.
            for op_id in ("x\ud800", "valid"):
                with self.subTest(op_id=ascii(op_id)):
                    [receipt] = self._call(apply_ops, {
                        **self._add(op_id, "a12 bad kind"), "op": "add\ud800"})
                    self.assertEqual(
                        (receipt["op"], receipt["error"]), (None, "bad_op"))
        self._in_each_mode(check)


def _run_one(case, name):
    """Run one unittest check under the published module-level pytest name
    (published-argv parity) while the class form serves the CI direct
    runner. Re-raises the target assertion's own diagnostic."""
    import unittest as _ut
    suite = _ut.TestSuite([case(name)])
    runner = _ut.TextTestRunner(verbosity=0, stream=sys.stderr)
    result = runner.run(suite)
    for _test, text in (result.failures + result.errors):
        raise AssertionError(text)

def test_an_op_id_that_is_not_utf8_is_refused():
    _run_one(UnstorableIdTest, "test_an_op_id_that_is_not_utf8_is_refused")

def test_a_reference_that_is_not_utf8_reaches_no_other_op():
    _run_one(UnstorableIdTest,
             "test_a_reference_that_is_not_utf8_reaches_no_other_op")

def test_a_pointer_identity_that_is_not_utf8_is_refused():
    _run_one(UnstorableIdTest,
             "test_a_pointer_identity_that_is_not_utf8_is_refused")

def test_the_answer_does_not_repeat_an_op_kind_that_is_not_utf8():
    _run_one(UnstorableIdTest,
             "test_the_answer_does_not_repeat_an_op_kind_that_is_not_utf8")

def test_map_mode_denies_per_op():
    _run_one(MapModeDeniesPerOpTest, "test_map_mode_denies_per_op")

def test_denied_op_is_not_an_oracle():
    _run_one(DeniedOpIsNotAnOracleTest, "test_denied_op_is_not_an_oracle")

def test_scoped_file_denies_per_op():
    _run_one(ScopedFileDeniesPerOpTest, "test_scoped_file_denies_per_op")

if __name__ == "__main__":
    unittest.main()