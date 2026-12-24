"""PostgreSQL gateway add must not fold into expiring or unclassified rows."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hermes-plugin/server"))
sys.path.insert(0, str(ROOT / "skills/memory/scripts"))

import postgres_add


class FakeGatewayAuthority:
    """Small fake for the SQL boundary used by the real gateway writer."""

    def __init__(self, candidate):
        self.candidate = candidate
        self.finish_args = None

    def _fetch_json(self, conn, deadline, statement, params):
        if "begin_add_v1" in statement:
            return {"status": "ready"}
        if "add_candidates_v1" in statement:
            after = params[3]
            return {"status": "ready", "rows": [self.candidate] if after < self.candidate["order"] else []}
        if "finish_add_v1" in statement:
            self.finish_args = params
            return {"status": "ready", "result": "stored" if params[5] is not None else "deduped"}
        raise AssertionError(f"unexpected gateway SQL: {statement}")


class PostgresDurableExpiryParity(unittest.TestCase):
    def test_gateway_add(self):
        cutoff = "2026-12-31T00:00:00Z"
        incoming_content = "  The blue harbor  "
        # `expiring` is the durable marker; absence is treated as unsafe too.
        for marker, projection, expected_content, label in (
            ({"expiring": True}, {"type": "state", "expires_at": cutoff},
             incoming_content, "expiring"),
            ({}, {"type": "fact", "expires_at": cutoff},
             incoming_content, "missing marker"),
            ({"expiring": False}, {"type": "fact", "expires_at": None},
             None, "durable"),
        ):
            with self.subTest(label=label):
                candidate = {
                    "id": str(UUID(int=3)), "order": 1, "content": "The blue harbor",
                    "embedding": None, "projection": projection, **marker,
                }
                authority = FakeGatewayAuthority(candidate)
                request = {
                    "content": incoming_content, "type": "fact", "signal": "test",
                    "taint": 0, "tags": "", "source_ref": "test:durable-expiry",
                    "expiry_class": None, "inject_until": None,
                }
                prepared = type("Prepared", (), {
                    "content": incoming_content,
                    "availability": None,
                    "vector_for": staticmethod(lambda _content: None),
                    "model_identity": None,
                })()
                with patch("storelib.prepared_embedding.prepare_embedding", return_value=prepared), \
                     patch("storelib.schema.now_iso", return_value="2026-01-01T00:00:00Z"), \
                     patch.object(postgres_add, "_entity_set", return_value={"entities": []}):
                    postgres_add.write_add(
                        authority, Mock(spec=["rollback"]), 30, "principal", "project:test", UUID(int=1),
                        UUID(int=2), request,
                    )

                self.assertIsNotNone(authority.finish_args)
                # finish_add_v1 args: key tuple, id, stored content, projection, expiry...
                self.assertEqual(authority.finish_args[6], expected_content)
                self.assertIsNone(authority.finish_args[8])
                self.assertEqual(candidate["projection"]["expires_at"], None if label == "durable" else cutoff)


if __name__ == "__main__":
    unittest.main()
