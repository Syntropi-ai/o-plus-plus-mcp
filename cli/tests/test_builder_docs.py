"""Every `opp` command in docs/BUILDER.md and the build-on-o-plus-plus skill runs, in order, against the fake server.

The documented commands go through the real argparse and command code, so a
flag or command that doesn't exist fails here. What stands in for live O++ and
for the person:
- the fake server answers every tool call;
- sign-ins succeed at once;
- the owner types `approve`;
- the `--on-event` command is recorded, never run;
- `opp agent mcp` reads two JSON-RPC lines from a list.
"""

from __future__ import annotations

import functools
import io
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from opp_cli import agent as agent_module
from opp_cli import approve as approve_module
from opp_cli import main as cli

from .fake_server import FakeServer, FakeSessions, FakeTransport

REPO = Path(__file__).resolve().parents[2]
DOCS = [REPO / "docs" / "BUILDER.md", REPO / "docs" / "skills" / "build-on-o-plus-plus" / "SKILL.md"]
SERVER = "https://qa.agent.syntropi.ai/mcp"
TOOLS = json.loads((REPO / "client" / "spec" / "tools-list.json").read_text())["tools"]


def documented_commands(path: Path) -> list[list[str]]:
    """The `opp ...` lines of every ```sh block, as argv without the leading `opp`."""
    commands, in_shell = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_shell = stripped in ("```sh", "```bash")
            continue
        if in_shell and stripped.startswith("opp "):
            commands.append(shlex.split(stripped)[1:])
    return commands


class ProxyTransport(FakeTransport):
    """What `opp agent mcp` needs beyond tool calls: tools/list, raw tools/call and the server's instructions."""

    instructions = None

    def list_tools(self) -> list[dict[str, Any]]:
        return TOOLS

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "tools/call"
        result = self.call_tool(params["name"], params["arguments"])
        return {"content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result}


class DocumentedCommandsRun(unittest.TestCase):
    def run_documented(self, path: Path) -> list[tuple[list[str], int, str]]:
        fake = FakeServer()
        handled: list[str] = []
        results = []

        def login_agent(server: str, name: str) -> dict[str, Any]:
            fake.signed_in.add(name)
            return {"claimed": True, "registration_id": "agent_reg_studyagent"}

        def agent_transport(server: str, name: str) -> ProxyTransport | None:
            return ProxyTransport(fake, name) if name in fake.signed_in else None

        class RecordingRunner(agent_module.EventRunner):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs, out=io.StringIO(), sleep=lambda seconds: None,
                                 run=lambda command, **_: handled.append(command) or mock.Mock(returncode=0))

            def run_forever(self) -> None:  # one pull stands in for the endless loop
                self.poll_once()

        mcp_input = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
                     json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"]
        mcp_output = io.StringIO()
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.dict(os.environ, {"OPP_SERVER": SERVER, "XDG_STATE_HOME": state}), \
                mock.patch.object(cli, "LiveSessions", lambda server: FakeSessions(fake)), \
                mock.patch.object(cli._client, "login_owner", lambda server: None), \
                mock.patch.object(cli._client, "login_agent", login_agent), \
                mock.patch.object(cli._client, "agent_transport", agent_transport), \
                mock.patch.object(agent_module, "EventRunner", RecordingRunner), \
                mock.patch.object(agent_module, "serve_stdio",
                                  functools.partial(agent_module.serve_stdio, stdin=mcp_input, stdout=mcp_output)), \
                mock.patch.object(approve_module, "approve",
                                  functools.partial(approve_module.approve, ask=lambda prompt: "approve",
                                                    interactive=True)):
            for argv in documented_commands(path):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                    argv = [str(REPO / a) if a.startswith("examples/") else a for a in argv]
                    try:
                        code = cli.main(argv)
                    except SystemExit as stop:  # argparse: --version exits 0; an unknown command or flag exits 2
                        if stop.code != 0:
                            self.fail(f"opp {shlex.join(argv)} -> exit {stop.code}: {err.getvalue()}")
                        code = 0
                results.append((argv, code, out.getvalue() + err.getvalue()))
        self.mcp_replies = [json.loads(line) for line in mcp_output.getvalue().splitlines()]
        self.handled = handled
        return results

    def test_builder_guide_commands_run_in_order(self) -> None:
        results = self.run_documented(DOCS[0])
        by_command = {}
        for argv, code, output in results:
            self.assertIn(code, (0, 2, 3), f"opp {shlex.join(argv)}\n{output}")
            by_command.setdefault(argv[0], []).append(code)
        self.assertEqual(by_command["validate"], [0])
        self.assertEqual(by_command["plan"], [2])
        self.assertEqual(by_command["apply"], [3], "apply leaves the grant to the owner")
        self.assertEqual(by_command["approve"], [0], "the owner sent the grant")
        self.assertTrue(self.handled, "agent run handled the catch-up wake")
        self.assertEqual([reply["id"] for reply in self.mcp_replies], [1, 2])
        self.assertEqual(len(self.mcp_replies[1]["result"]["tools"]), len(TOOLS))

    def test_skill_commands_run_in_order(self) -> None:
        results = self.run_documented(DOCS[1])
        self.assertTrue(results)
        for argv, code, output in results:
            self.assertIn(code, (0, 2, 3), f"opp {shlex.join(argv)}\n{output}")
        final_plan = [code for argv, code, _ in results if argv[0] == "plan"][-1]
        self.assertEqual(final_plan, 0, "after apply and approve, O++ matches the file")

    def test_every_documented_flag_is_one_opp_accepts(self) -> None:
        help_text = io.StringIO()
        parser = cli.parser()
        for action in parser._actions:  # noqa: SLF001 - argparse has no public walk
            help_text.write(" ".join(action.option_strings) + "\n")
            choices = getattr(action, "choices", None) or {}
            for sub in choices.values():
                for sub_action in sub._actions:  # noqa: SLF001
                    help_text.write(" ".join(sub_action.option_strings) + "\n")
                    for leaf in (getattr(sub_action, "choices", None) or {}).values():
                        for leaf_action in leaf._actions:  # noqa: SLF001
                            help_text.write(" ".join(leaf_action.option_strings) + "\n")
        accepted = set(help_text.getvalue().split())
        for path in DOCS:
            for flag in sorted(set(word for word in path.read_text().split() if word.startswith("`--"))):
                name = flag.strip("`,.:;()").split("=")[0].split("`")[0]
                with self.subTest(doc=path.name, flag=name):
                    self.assertIn(name, accepted)


if __name__ == "__main__":
    unittest.main()
