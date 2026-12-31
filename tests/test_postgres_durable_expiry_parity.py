"""PostgreSQL gateway add must not fold into expiring or unclassified rows."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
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


class ManyNeighborAuthority:
    """The SQL boundary of an add that links to every stored row."""

    def __init__(self, rows):
        self.rows, self.finish_args = rows, None

    def _fetch_json(self, conn, deadline, statement, params):
        if "begin_add_v1" in statement:
            return {"status": "ready"}
        if "add_candidates_v1" in statement:
            return {"status": "ready", "rows": self.rows[params[3]:params[3] + 16]}
        if "finish_add_v1" in statement:
            self.finish_args = params
            return {"status": "committed", "response": json.loads(params[-1])}
        raise AssertionError(f"unexpected gateway SQL: {statement}")


# 33 tags of one repeated word: they fill a row and add one word to its text.
ROOMY_TAGS = ",".join("-".join(["copper"] * count) for count in range(1, 34))
FULL_TAGS = f"{ROOMY_TAGS},{'copper-' * 24}x"


class PostgresNeighborTagLoss(unittest.TestCase):
    """Issue #766: a linked row that cannot take a new tag is reported."""

    TEXT = "Harbour relay {} uses copper wire beside the northern lantern gallery"

    def _add(self, stored_tags, tags):
        rows = [{"id": str(UUID(int=number)), "order": number, "expiring": False,
                 "content": self.TEXT.format(f"n{number}"), "embedding": None,
                 "projection": {"type": "fact", "tags": stored}}
                for number, stored in enumerate(stored_tags, start=1)]
        authority = ManyNeighborAuthority(rows)
        content = self.TEXT.format("new")
        prepared = SimpleNamespace(
            content=content, availability=None, profile="default", model_identity=None,
            vector_for=lambda _content: None)
        request = {"content": content, "type": "fact", "signal": "test",
                   "taint": "trusted_internal", "tags": tags, "source_ref": "",
                   "expiry_class": None, "inject_until": None}
        with patch("storelib.prepared_embedding.prepare_embedding", return_value=prepared):
            receipt = postgres_add.write_add(
                authority, Mock(spec=["rollback"]), 30, "principal", "project:test",
                UUID(int=1), UUID(int=2), request)
        # finish_add_v1 args: ..., changes (11), sets, pairs (13), response.
        changes, pairs = (json.loads(authority.finish_args[index]) for index in (11, 13))
        self.assertEqual(len(pairs), len(rows), "every stored row must be linked")
        losses = [warning for warning in receipt["response"].get("warnings", [])
                  if warning["type"] == "tags_truncated"]
        return [change["tags"] for change in changes], losses, authority.finish_args[-1]

    def test_full_neighbor_is_reported(self):
        self.assertEqual(len(FULL_TAGS), 4096)
        changes, losses, _ = self._add([FULL_TAGS], "gallery,wire")
        self.assertEqual(changes, [], "a full row must stay as it is")
        self.assertEqual([(loss["count"], loss["limit"]) for loss in losses], [(2, 4096)])
        self.assertIn(f"of memory {UUID(int=1)} were left out", losses[0]["message"])

    def test_partly_full_neighbor_is_changed_and_reported(self):
        long_tag = "northern-" * 25 + "gallery"
        changes, losses, _ = self._add([ROOMY_TAGS], f"wire,{long_tag}")
        self.assertEqual(changes, [f"{ROOMY_TAGS},wire"])
        self.assertEqual([loss["count"] for loss in losses], [1])

    def test_neighbor_with_room_is_not_reported(self):
        changes, losses, _ = self._add(["copper"], "wire")
        self.assertEqual((changes, losses), (["copper,wire"], []))

    def test_many_full_neighbors_keep_the_response_small(self):
        # finish_add_v1 refuses a response of more than 65,536 bytes.
        _, losses, encoded = self._add([FULL_TAGS] * 600, "gallery,wire")
        self.assertEqual(sum(loss["count"] for loss in losses), 1200)
        self.assertLess(len(encoded), 8192)


if __name__ == "__main__":
    unittest.main()
