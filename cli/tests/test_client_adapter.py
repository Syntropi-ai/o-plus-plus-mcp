"""The adapter against the real opp_client (no network)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from importlib import metadata
from pathlib import Path
from unittest import mock

from opp_client import OppTransportError, Transport
from opp_client.errors import tool_error_from_jsonrpc

from opp_cli import _client
from opp_cli._client import EVENTS_PULL_WAIT_MS, jsonrpc_error, server_host, with_pull_timeout

CLI = Path(__file__).resolve().parents[1]
CLIENT = CLI.parent / "client" / "python"


class AdapterTests(unittest.TestCase):
    def test_a_held_pull_outlasts_wait_ms_by_ten_seconds(self):
        self.assertEqual(with_pull_timeout(Transport("https://qa.agent.syntropi.ai/mcp", timeout=5)).timeout,
                         EVENTS_PULL_WAIT_MS / 1000 + 10)
        self.assertEqual(with_pull_timeout(Transport("https://qa.agent.syntropi.ai/mcp", timeout=120)).timeout, 120)

    def test_agent_sessions_get_the_pull_timeout(self):
        auth = mock.Mock()
        auth.has_credential.return_value = True
        with mock.patch.object(_client, "AgentCredentialAuth", return_value=auth), \
                mock.patch.object(_client, "Transport", side_effect=lambda url, a, **kw: Transport(url, a, **kw, timeout=5)):
            transport = _client.agent_transport("https://qa.agent.syntropi.ai/mcp", "kit")
        assert transport is not None
        self.assertGreaterEqual(transport.timeout, EVENTS_PULL_WAIT_MS / 1000 + 10)

    def test_jsonrpc_errors_round_trip(self):
        self.assertEqual(jsonrpc_error(tool_error_from_jsonrpc({"code": -32602, "message": "bad", "data": {"x": 1}})),
                         {"code": -32602, "message": "bad", "data": {"x": 1}})
        self.assertEqual(jsonrpc_error(tool_error_from_jsonrpc({"code": -32012, "message": "denied"})),
                         {"code": -32012, "message": "denied"})
        self.assertEqual(jsonrpc_error(OppTransportError("server_error", "HTTP 503", status=503, retryable=True))["data"],
                         {"code": "server_error", "retryable": True})

    def test_any_raw_jsonrpc_code_is_forwarded_unchanged(self):
        self.assertEqual(jsonrpc_error(tool_error_from_jsonrpc({"code": -32029, "message": "slow down",
                                                                "data": {"retry_after_seconds": 7}})),
                         {"code": -32029, "message": "slow down", "data": {"retry_after_seconds": 7}})

    def test_data_survives_the_fallback_branch(self):
        error = OppTransportError("bad_gateway", "HTTP 502", status=502, retryable=True, details={"data": {"hint": 1}})
        self.assertEqual(jsonrpc_error(error)["data"]["data"], {"hint": 1})

    def test_server_host_matches_the_credential_store_key(self):
        self.assertEqual(server_host("https://qa.agent.syntropi.ai/mcp"), "qa.agent.syntropi.ai")
        self.assertEqual(server_host("http://localhost:8080/mcp"), "localhost_8080")


class PackagingTests(unittest.TestCase):
    def setUp(self):
        # The build below uses the installed setuptools, and cli/pyproject.toml's PEP 639 license needs the setuptools
        # its build-system requires; an older one would fail the build for a reason unrelated to opp_cli.
        requires = tomllib.loads((CLI / "pyproject.toml").read_text(encoding="utf-8"))["build-system"]["requires"]
        requirement = next(r for r in requires if r.startswith("setuptools"))
        minimum = int(requirement.removeprefix("setuptools>=").split(".")[0])
        try:
            installed = metadata.version("setuptools")
        except metadata.PackageNotFoundError:
            self.skipTest(f"setuptools isn't installed; building cli/ needs {requirement}")
        if int(installed.split(".")[0]) < minimum:
            self.skipTest(f"setuptools {installed} can't build cli/, which needs {requirement}")

    def test_the_schema_loads_from_a_built_package(self):
        """Build opp_cli as an install would (packages + package-data), then load the schema from that copy only."""
        with tempfile.TemporaryDirectory() as build, tempfile.TemporaryDirectory() as elsewhere:
            subprocess.run([sys.executable, "-c", "from setuptools import setup; setup()", "-q", "build_py",
                            "--build-lib", build], cwd=CLI, check=True, capture_output=True)
            self.assertTrue((Path(build) / "opp_cli" / "opp-setup.schema.json").is_file())
            probe = ("import opp_cli.setup_file as s; assert 'opp_cli' in s.__file__ and s.__file__.startswith(%r); "
                     "print(s.schema()['title'])" % build)
            result = subprocess.run([sys.executable, "-c", probe], cwd=elsewhere, capture_output=True, text=True,
                                    env={**os.environ, "PYTHONPATH": os.pathsep.join([build, str(CLIENT)])})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "O++ setup file")


if __name__ == "__main__":
    unittest.main()
