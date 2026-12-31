"""Issue #666 AC2: only an entry that names this run's seeded row is delivery.

Runs standalone: python tests/test_canary_run_scoped_evidence.py
"""
import importlib.util
import os
import subprocess
import sys
import types
import unittest
import unittest.mock
from pathlib import Path

# Imported first: it pins the decoy store and runs the store guard.
import test_canary_reused_dir_evidence as base
import _store_guard  # noqa: F401
from storelib import delivery_ledger

sys.path.insert(0, str(base.REPO_ROOT / "tests" / "support"))
import fake_executor  # noqa: E402

LANES = ("hermes-provider-mode", "hermes-gateway")


class LaneAttributionTest(unittest.TestCase):

    def _lane(self, lane, name, rows_for):
        """Run one lane whose probe records ``rows_for(seeded_id)`` through
        the real ledger."""
        mod = base.load_canary()
        data_dir = base.data_dir_for(name)
        session = mod.CANARY_SESSION_ID
        delivery_ledger.record(str(data_dir), session,
                               [base.row("old-row")], "session_start")
        seeded = []
        real_seed = mod.seed_row

        def capture_seed(*args, **kwargs):
            seeded.append(real_seed(*args, **kwargs))
            return seeded[-1]

        def deliver(*_ignored):
            delivery_ledger.record(
                str(data_dir), session,
                [base.row(rid) for rid in rows_for(seeded[-1])],
                "user_prompt")

        class Harness:
            def start(self, argv, env, cwd):
                return True

            def inject_event(self, payload):
                deliver()

            def stop(self):
                pass

        with unittest.mock.patch.object(mod, "seed_row", capture_seed):
            return mod.run_hermes_lane(
                lane, base.hermes_root_for(name), data_dir, "cdf4c76", None,
                command_runner=base.version_runner(deliver),
                gateway_harness=Harness())

    def test_another_row_recorded_during_the_probe_is_not_delivery(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                result = self._lane(lane, "foreign-" + lane,
                                    lambda seeded: ["another-writer-row"])
                self.assertEqual(result["verdict"], "fail", result)
                self.assertTrue(result["reason"].endswith(
                    "delivery-unverified"), result)

    def test_the_seeded_row_recorded_during_the_probe_is_delivery(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                result = self._lane(lane, "seeded-" + lane,
                                    lambda seeded: [seeded])
                self.assertEqual(result["verdict"], "pass", result)


class EvidenceRuleTest(unittest.TestCase):

    def setUp(self):
        self.mod = base.load_canary()
        self.data_dir = base.data_dir_for("rule-" + self._testMethodName)
        self.ops = self.data_dir / "ops"
        self.ops.mkdir()
        self.decisions = self.data_dir / "zmem-decisions.log"

    def _evidence(self, seeded, pre_ops=None, pre_size=0):
        return self.mod._delivery_evidence(
            self.data_dir, self.decisions, pre_size,
            {} if pre_ops is None else pre_ops, seeded_row=seeded)

    def test_ledger_and_segment_must_name_the_seeded_row(self):
        for name, body in (
                ("%s.ledger" % ("a" * 32),
                 '{"entries": [{"id": "old"}, {"id": "mine"}]}'),
                ("%s.ledger.seg.%s" % ("a" * 32, "b" * 32),
                 '{"id": "old"}\n{"id": "mine"}\n')):
            with self.subTest(name=name[-8:]):
                path = self.ops / name
                path.write_text(body, encoding="utf-8")
                self.assertTrue(self._evidence("mine"))
                self.assertFalse(self._evidence("other"))
                path.unlink()

    def test_decision_line_must_inject_the_seeded_row(self):
        for line, expected in (
                ("status=injected reason=ok ids=['mine'] all=['mine']", True),
                ("status=injected reason=ok ids=['old'] all=['old']", False),
                ("status=injected reason=ok ids=['old'] all=['mine']", False),
                ("status=silent reason=x ids=['mine'] all=['mine']", False)):
            with self.subTest(line=line):
                self.decisions.write_text("[1] zmem-hook %s\n" % line,
                                          encoding="utf-8")
                self.assertEqual(self._evidence("mine"), expected)
                self.assertEqual(
                    self._evidence("mine", self.mod._BASELINE_UNKNOWN),
                    expected)

    def test_unknown_seeded_row_fails_closed(self):
        (self.ops / ("%s.ledger" % ("a" * 32))).write_text(
            '{"entries": [{"id": "mine"}]}', encoding="utf-8")
        self.decisions.write_text(
            "[1] zmem-hook status=injected reason=ok ids=['mine']\n",
            encoding="utf-8")
        for seeded in (None, "", 7):
            with self.subTest(seeded=seeded):
                self.assertFalse(self._evidence(seeded))
        self.assertFalse(self.mod._delivery_evidence(
            self.data_dir, self.decisions, 0, {}))


class ReusedDirRealDeliveryTest(unittest.TestCase):
    """A real current delivery still passes on a data dir that already holds
    earlier runs' canary rows. The stand-in loads the adapter the lane
    installed and runs the real provider hook; it is not a Hermes checkout."""

    def _stand_in(self, mod, session):
        def probe(env, cwd, argv):
            agent = types.ModuleType("agent")
            runtime = types.ModuleType("agent.memory_provider")
            runtime.MemoryProvider = type("MemoryProvider", (), {})
            agent.memory_provider = runtime
            adapter = (Path(cwd).parent / "hermes-home" / "plugins"
                       / "memory" / "zmem")

            def load(name, filename):
                spec = importlib.util.spec_from_file_location(
                    "%s_%s" % (name, session), adapter / filename)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module

            with unittest.mock.patch.dict(os.environ, env, clear=True), \
                    unittest.mock.patch.dict(sys.modules, {
                        "agent": agent, "agent.memory_provider": runtime}), \
                    unittest.mock.patch.object(sys, "dont_write_bytecode",
                                               True):
                plugin = load("zmem_666_provider", "__init__.py")
                deadline = load("zmem_666_transport",
                                "transport.py").DeadlineExecutor()
                deadline.run = lambda fn, _s: fn()
                scheduler = fake_executor.FakeExecutor()
                submit = scheduler.submit
                scheduler.submit = lambda fn, delay_s=None: submit(
                    fn, 0.0 if delay_s is None else delay_s)
                provider = plugin.ZmemMemoryProvider(
                    scheduler=scheduler, deadline=deadline)
                provider.pre_llm_call(
                    session_id=session,
                    user_message=argv[argv.index("-q") + 1])
        return probe

    def test_each_run_on_one_dir_delivers_its_own_row(self):
        mod = base.load_canary()
        data_dir = base.data_dir_for("reuse-real")
        root = base.hermes_root_for("reuse-real")
        seeded = []
        real_seed = mod.seed_row

        def capture_seed(*args, **kwargs):
            seeded.append(real_seed(*args, **kwargs))
            return seeded[-1]

        with unittest.mock.patch.object(mod, "seed_row", capture_seed):
            # Enough runs that old canary rows outnumber the recall limit:
            # without the run tag in the prompt, a later run misses its row.
            for run in range(18):
                result = mod.run_hermes_lane(
                    "hermes-provider-mode", root, data_dir, "cdf4c76", None,
                    command_runner=base.version_runner(
                        self._stand_in(mod, "reuse-session-%d" % run)))
                self.assertEqual(result["verdict"], "pass", (run, result))
        self.assertEqual(len(set(seeded)), len(seeded), seeded)


if __name__ == "__main__":
    unittest.main()
