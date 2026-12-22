"""Exercise the plugin's registered argparse handler without starting Hermes/LLMs."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fixtures import accept_fixture_blackboard

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cybernetics_cli_test", ROOT / "__init__.py",
                                            submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cybernetics-cli-")
        self.home = Path(self.temp.name)
        env = patch.dict(os.environ, {"HERMES_HOME": self.temp.name, "HERMES_KANBAN_HOME": self.temp.name,
                                      "HERMES_KANBAN_DB": "", "HERMES_KANBAN_BOARD": ""})
        env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(env.stop)
        # Close any lazy session-wake connection before the fixture HOME is removed.
        self.addCleanup(plugin.state._reset_connection_for_tests)
        self.parser = argparse.ArgumentParser()
        plugin._setup(self.parser)

    def run_cli(self, *argv):
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            code = plugin._run(self.parser.parse_args(argv))
        self.assertEqual(code, 0)
        return json.loads(capture.getvalue())

    def test_cli_branch_evidence_and_completion(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["bind-task","project","t_12345678"])
        project=self.run_cli("start","cli-session","--goal","原目标");pid=project["id"]
        self.run_cli("confirm",pid,"--charter","主干")
        accept_fixture_blackboard(plugin.state,pid,self.home)
        artifact,report=self.home/"artifact.txt",self.home/"review.txt"
        artifact.write_text("real fixture artifact",encoding="utf-8")
        report.write_text("independent fixture report",encoding="utf-8")
        p=self.run_cli("record-evidence",pid,"fixture","--artifact",str(artifact),"--producer","worker","--summary","产物")
        eid=p["evidence"][-1]["id"]
        self.assertFalse(self.run_cli("completion-check",pid)["ready"])
        self.run_cli("verify-evidence",pid,eid,"--verifier","reviewer","--report",str(report),"--summary","已核验")
        self.assertTrue(self.run_cli("completion-check",pid)["ready"])
        self.assertEqual(self.run_cli("progress",pid)["evidence_summary"],{"total":1,"verified":1})
        self.assertEqual(self.run_cli("complete",pid)["status"],"completed")

if __name__ == "__main__":
    unittest.main()
