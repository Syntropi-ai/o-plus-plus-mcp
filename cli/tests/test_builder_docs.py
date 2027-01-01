"""Every `opp` command in docs/BUILDER.md and the build-on-o-plus-plus skill runs, in order, against the fake server, as the role the doc names.

Each ```sh block that runs opp starts with `# as: agent`, `# as: person` or
`# as: owner`, and its commands run with only that role's sign-ins:
- **agent:** its own agent sign-ins, no owner sign-in, and no terminal;
- **person:** an interactive terminal, as the agent's OS user (types the claim
  code);
- **owner:** the owner's sign-in only; no agent is signed in under the owner's
  config directory.

Python blocks that set follows run as agent `example-app`, with the generated client.
What stands in for live O++ and for people:
- the fake server answers every tool call;
- the owner types `approve`;
- the `--on-event` command is recorded, never run, and `./handle-*.sh` fails
  with status 7;
- `opp agent mcp` reads two JSON-RPC lines from a list.
"""

from __future__ import annotations

import argparse
import functools
import io
import json
import os
import re
import shlex
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from opp_client import AgentCredentialAuth, OppAuthError, OppTools

from opp_cli import agent as agent_module
from opp_cli import approve as approve_module
from opp_cli import main as cli
from opp_cli.apply import EXIT_APPROVALS_PENDING, EXIT_OK, apply
from opp_cli.plan import build_plan
from opp_cli.setup_file import parse

from .fake_server import FakeServer, FakeSessions, FakeTransport

REPO = Path(__file__).resolve().parents[2]
BUILDER = REPO / "docs" / "BUILDER.md"
SKILL = REPO / "docs" / "skills" / "build-on-o-plus-plus" / "SKILL.md"
DOCS = [BUILDER, SKILL]
TOOLS = json.loads((REPO / "client" / "spec" / "tools-list.json").read_text())["tools"]
ROLES = ("agent", "person", "owner")
FAILING_COMMAND_STATUS = 7


def documented_steps(path: Path) -> list[tuple[str, str, Any]]:
    """(role, "opp", argv without the leading `opp`) per command, and ("agent", "python", code) per follows block, in order."""
    steps: list[tuple[str, str, Any]] = []
    block: list[str] | None = None
    language = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            if block is None:
                block, language = [], stripped[3:]
                continue
            commands = [shlex.split(text)[1:] for text in block if text.startswith("opp ")]
            if language in ("sh", "bash") and commands:
                marker = re.fullmatch(r"# as: (\w+)", block[0])
                assert marker and marker.group(1) in ROLES, f"{path.name}: a sh block running opp needs `# as: <role>`"
                steps += [(marker.group(1), "opp", argv) for argv in commands]
            if language == "python" and any("space_set_follow" in text for text in block):
                steps.append(("agent", "python", "\n".join(block)))
            block = None
            continue
        if block is not None:
            block.append(stripped if language in ("sh", "bash") else line)
    return steps


def fenced_blocks(path: Path, language: str) -> list[str]:
    """The text of each ```<language> block, as written."""
    return re.findall(rf"^```{language}\n(.*?)^```", path.read_text(encoding="utf-8"), flags=re.M | re.S)


def subparser_for(parser: argparse.ArgumentParser, words: list[str]) -> argparse.ArgumentParser:
    """The (sub)parser that owns the flags of `opp <words...>`."""
    for word in words:
        choices = next((a.choices for a in parser._actions if isinstance(a.choices, dict)), None)  # noqa: SLF001
        if not choices or word not in choices:
            break
        parser = choices[word]
    return parser


def flags_of(parser: argparse.ArgumentParser) -> set[str]:
    return {flag for action in parser._actions for flag in action.option_strings}  # noqa: SLF001


class ProxyTransport(FakeTransport):
    """What `opp agent mcp` needs beyond tool calls: tools/list, raw tools/call and the server's instructions."""

    instructions = None

    def list_tools(self) -> list[dict[str, Any]]:
        return TOOLS

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "tools/call"
        result = self.call_tool(params["name"], params["arguments"])
        return {"content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result}


class OwnerSessions(FakeSessions):
    """The owner's own OS user: no agent is signed in under the owner's config directory."""

    def agent(self, name: str) -> OppTools | None:
        return None


class AgentSessions(FakeSessions):
    """An agent's OS user: its agents are signed in, the owner never is."""

    def owner(self) -> OppTools:
        raise OppAuthError("not_signed_in", "Not signed in; run the device-code sign-in first.")


class DocumentedCommandsRun(unittest.TestCase):
    def run_documented(self, path: Path) -> list[tuple[str, list[str], int, str]]:
        fake = FakeServer()
        handled: list[str] = []
        results = []
        role = ""
        claimed: set[str] = set()

        def login_owner(server: str) -> None:
            self.assertEqual(role, "owner", "only the owner runs `opp login`")

        def terminal_input(prompt: str) -> str:
            if role != "person":
                raise EOFError  # an agent's shell has no terminal to type the claim code into
            return "ABCD-EFGH"

        def complete_claim(auth: AgentCredentialAuth, code: str) -> dict[str, Any]:
            claimed.add(auth.agent_name)
            fake.signed_in.add(auth.agent_name)
            return {"claimed": True, "registration_id": "agent_reg_exampleapp"}

        def agent_transport(server: str, name: str) -> ProxyTransport | None:
            return ProxyTransport(fake, name) if role != "owner" and name in fake.signed_in else None

        def run_command(command: str, **_: Any) -> mock.Mock:
            handled.append(command)
            return mock.Mock(returncode=FAILING_COMMAND_STATUS if command.startswith("./handle-") else 0)

        class RecordingRunner(agent_module.EventRunner):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs, out=io.StringIO(), sleep=lambda seconds: None, run=run_command)

            def run_forever(self) -> None:  # one pull stands in for the endless loop
                self.poll_once()

        sessions = {"owner": OwnerSessions(fake), "agent": AgentSessions(fake), "person": AgentSessions(fake)}
        mcp_input = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
                     json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"]
        mcp_output = io.StringIO()
        real_serve_stdio = agent_module.serve_stdio

        def serve_scripted_stdio(name: str, transport: Any, **_: Any) -> None:
            real_serve_stdio(name, transport, stdin=mcp_input, stdout=mcp_output)

        with tempfile.TemporaryDirectory() as state, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": state, "OPP_CONFIG_DIR": state}), \
                mock.patch.object(cli, "LiveSessions", lambda server: sessions[role]), \
                mock.patch.object(cli._client, "login_owner", login_owner), \
                mock.patch.object(AgentCredentialAuth, "register", lambda auth, replace=False: None), \
                mock.patch.object(AgentCredentialAuth, "status", lambda auth: {
                    "claimed": auth.agent_name in claimed, "registration_id": "agent_reg_exampleapp"}), \
                mock.patch.object(AgentCredentialAuth, "start_claim",
                                  lambda auth, login_hint=None: {"verification_uri": "https://claim.example/x"}), \
                mock.patch.object(AgentCredentialAuth, "complete_claim", complete_claim), \
                mock.patch("builtins.input", terminal_input), \
                mock.patch.object(cli, "_has_terminal", lambda: role == "person"), \
                mock.patch.object(cli._client, "agent_transport", agent_transport), \
                mock.patch.object(agent_module, "EventRunner", RecordingRunner), \
                mock.patch.object(agent_module, "serve_stdio", serve_scripted_stdio), \
                mock.patch.object(approve_module, "approve",
                                  functools.partial(approve_module.approve, ask=lambda prompt: "approve",
                                                    interactive=True)):
            os.environ.pop("OPP_SERVER", None)  # the docs pass --server on every command
            for role, kind, payload in documented_steps(path):
                if kind == "python":
                    signed_in = 'tools = OppTools(Transport(SERVER, auth=AgentCredentialAuth(SERVER, agent_name="example-app")))'
                    code = textwrap.dedent(payload).replace(signed_in, "")
                    self.assertNotIn("Transport(", code, "the follows block may only sign in as example-app, as replaced here")
                    exec(code, {"tools": OppTools(FakeTransport(fake, "example-app"))})  # noqa: S102 - the doc's own code
                    results.append((role, ["<python follows>"], 0, ""))
                    continue
                out, err = io.StringIO(), io.StringIO()
                argv = [str(REPO / a) if a.startswith("examples/") else a for a in payload]
                with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                    try:
                        code = cli.main(argv)
                    except SystemExit as stop:  # --version and --stop-on-error exit; argparse exits 2
                        code = stop.code if isinstance(stop.code, int) else 1
                results.append((role, argv, code, out.getvalue() + err.getvalue()))
        self.fake = fake
        self.mcp_replies = [json.loads(line) for line in mcp_output.getvalue().splitlines()]
        self.handled = handled
        return results

    def assert_ran(self, results: list[tuple[str, list[str], int, str]],
                   expected: list[tuple[str, str, int]]) -> None:
        """Each step's role, command words before the first argument, and exit code."""
        def words(argv: list[str]) -> str:
            return " ".join(argv[:2]) if argv[0] == "agent" else argv[0]
        ran = [(role, words(argv), code) for role, argv, code, _ in results]
        self.assertEqual(ran, expected, "\n\n".join(f"[{r}] opp {shlex.join(a)} -> {c}\n{o}" for r, a, c, o in results))

    def assert_owner_side_left_only_follows(self, output: str) -> None:
        """Nothing unresolved or in conflict; each agent's follows are left to it, with the command it runs."""
        self.assertEqual([line for line in output.splitlines() if line.strip().startswith(("- ", "x "))], [])
        for name in ("example-app",):
            self.assertIn(f"follows left for the agent: {name!r} isn't signed in here, so it runs "
                          f"`opp apply --as-agent {name} <setup file>`", output)

    def assert_agents_set_their_own_follows(self) -> None:
        self.assertEqual(len(self.fake.follows["example-app"]), 1, "example-app set its own follow")

    def test_builder_guide_commands_run_in_order_as_their_role(self) -> None:
        results = self.run_documented(BUILDER)
        self.assert_ran(results, [
            ("agent", "--version", 0),
            ("person", "agent login", 0),
            ("owner", "login", 0),
            ("agent", "validate", 0),
            ("owner", "plan", 2),  # changes; the agent's follows are left to it, which isn't a failure
            ("owner", "apply", 0),  # the starter has no grant, so nothing waits for approve
            ("agent", "apply", 0),  # --as-agent example-app
            ("agent", "<python follows>", 0),  # the from-code route: the follow is already set
            ("agent", "agent run", 0),
            ("agent", "agent run", FAILING_COMMAND_STATUS),  # --once --stop-on-error: the command's status
            ("agent", "agent run", 0),  # --once --skip-failed: exits 0 though the command failed
            ("agent", "agent mcp", 0),
        ])
        apply_output = next(output for role, argv, _, output in results if argv[0] == "apply")
        self.assert_owner_side_left_only_follows(apply_output)
        self.assertNotIn("NOT sent", apply_output, "nothing waits for the owner")
        self.assert_agents_set_their_own_follows()
        self.assertIn("./handle-wake.sh", self.handled)
        self.assertEqual([reply["id"] for reply in self.mcp_replies], [1, 2])
        self.assertEqual(len(self.mcp_replies[1]["result"]["tools"]), len(TOOLS))

    def test_skill_commands_run_in_order_as_their_role(self) -> None:
        results = self.run_documented(SKILL)
        self.assert_ran(results, [
            ("agent", "--version", 0),
            ("agent", "validate", 0),
            ("person", "agent login", 0),
            ("owner", "login", 0),
            ("owner", "plan", 2),
            ("owner", "apply", 0),
            ("owner", "plan", 0),
            ("agent", "apply", 0),
            ("agent", "<python follows>", 0),
            ("agent", "agent run", 0),
            ("agent", "agent mcp", 0),
        ])
        final_plan = [output for role, argv, _, output in results if argv[0] == "plan"][-1]
        self.assert_owner_side_left_only_follows(final_plan)
        self.assertNotIn("! ", final_plan, "nothing waits for the owner")
        self.assert_agents_set_their_own_follows()

    def test_the_documented_commands_never_touch_the_callers_config_directory(self) -> None:
        """A live agent credential in the developer's own config: the documented commands neither read it, change
        it, nor send anything with it (a real provider would get the request)."""
        from opp_client import CredentialStore
        with tempfile.TemporaryDirectory() as real:
            canary = Path(real) / "credentials" / "agent.syntropi.ai" / "agent-example-app.json"
            canary.parent.mkdir(parents=True, mode=0o700)
            os.chmod(canary.parent.parent, 0o700)
            canary.write_text(json.dumps({
                "kind": "agent", "claimed": True, "revocation_endpoint": "https://auth.example.test/revoke",
                "token_endpoint": "https://auth.example.test/token",
                "registration": {"id": "agent_reg_real", "identity": {"assertion": "a",
                                                                      "refresh_token": {"value": "real"}}}}))
            before = sorted((p.name, p.read_bytes()) for p in canary.parent.iterdir())
            read, sent = [], []
            real_read = CredentialStore.read

            def recording_read(store: CredentialStore) -> Any:
                read.append(store.path)
                return real_read(store)

            with mock.patch.dict(os.environ, {"OPP_CONFIG_DIR": real}), \
                    mock.patch.object(CredentialStore, "read", recording_read), \
                    mock.patch("opp_client.auth._http.post_form", lambda url, form, **_: sent.append(url)), \
                    mock.patch("opp_client.auth._http.post_json", lambda url, body, **_: sent.append(url)):
                self.run_documented(BUILDER)
                self.run_documented(SKILL)
            self.assertTrue(read, "the commands do read credentials: in their own directory")
            self.assertEqual([path for path in read if str(path).startswith(real)], [])
            self.assertEqual(sent, [])
            self.assertEqual(sorted((p.name, p.read_bytes()) for p in canary.parent.iterdir()), before)

    def test_the_documented_grant_fragment_gives_the_starter_agent_a_grant_only_the_owner_sends(self) -> None:
        """The guide's grant YAML, added to examples/starter.yaml: apply leaves it waiting, opp approve sends it."""
        import yaml
        fragment = yaml.safe_load(next(block for block in fenced_blocks(BUILDER, "yaml") if "grant:" in block))
        starter = yaml.safe_load((REPO / "examples" / "starter.yaml").read_text(encoding="utf-8"))
        for name, entry in fragment["agents"].items():
            starter["agents"][name].update(entry)
        setup = parse(yaml.safe_dump(starter, sort_keys=False),
                      {"MEMBER_EMAIL": "you@example.com", "AGENT_REGISTRATION_ID": "agent_reg_exampleapp"})
        fake = FakeServer()
        out = io.StringIO()
        self.assertEqual(apply(build_plan(setup, FakeSessions(fake)), FakeSessions(fake), "starter.yaml", out),
                         EXIT_APPROVALS_PENDING, out.getvalue())
        self.assertIn("NOT sent", out.getvalue())
        self.assertEqual(fake.grants, {}, "apply never sends a grant")
        code = approve_module.approve(setup, OwnerSessions(fake), setup.data["server"], ask=lambda prompt: "approve",
                                      out=io.StringIO(), interactive=True)
        self.assertEqual(code, EXIT_OK)
        grant = fake.grants["agent_reg_exampleapp"]
        self.assertEqual((grant["per_task_max_credits"], grant["monthly_commitment_max_credits"]), ("100", "1000"))

    def test_agent_cannot_run_the_owner_steps(self) -> None:
        """What the docs tell agents not to do: plan, apply or approve without the owner, or log in with no terminal."""
        for doc in DOCS:
            for argv in [a for role, kind, a in documented_steps(doc) if role == "owner" and kind == "opp"
                         and a[0] in ("plan", "apply")][:1] + \
                        [a for role, kind, a in documented_steps(doc) if role == "person"][:1]:
                with self.subTest(doc=doc.name, command=argv[:2]):
                    fake = FakeServer()
                    out = io.StringIO()
                    argv = [str(REPO / a) if a.startswith("examples/") else a for a in argv]
                    with tempfile.TemporaryDirectory() as config, \
                            mock.patch.dict(os.environ, {"OPP_CONFIG_DIR": config}), \
                            mock.patch.object(cli, "LiveSessions", lambda server: AgentSessions(fake)), \
                            mock.patch.object(AgentCredentialAuth, "register", lambda auth, replace=False: None), \
                            mock.patch.object(AgentCredentialAuth, "status",
                                              lambda auth: {"claimed": False, "registration_id": None}), \
                            mock.patch.object(AgentCredentialAuth, "start_claim",
                                              lambda auth, login_hint=None: {"verification_uri": "https://claim.example/x"}), \
                            mock.patch("builtins.input", side_effect=EOFError), \
                            mock.patch.object(cli, "_has_terminal", lambda: False), \
                            mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
                        code = cli.main(argv)
                    self.assertEqual(code, 1, out.getvalue())
                    self.assertEqual(fake.writes(), [], "nothing is sent")

    def test_every_documented_flag_belongs_to_its_command(self) -> None:
        """Commands in sh blocks and `opp ...` spans check flags against their own subcommand; a bare `--flag` against any."""
        parser = cli.parser()
        every_flag = set().union(*(flags_of(p) for p in self.all_parsers(parser)))
        for path in DOCS:
            text = path.read_text(encoding="utf-8")
            commands = [argv for _, kind, argv in documented_steps(path) if kind == "opp"]
            commands += [shlex.split(span)[1:] for span in re.findall(r"`(opp [^`]+)`", text)]
            for argv in commands:
                own = flags_of(subparser_for(parser, argv)) | flags_of(parser)
                for word in argv:
                    if word.startswith("--"):
                        with self.subTest(doc=path.name, command=argv[:2], flag=word):
                            self.assertIn(word.split("=")[0], own)
            for flag in set(re.findall(r"`(--[a-z-]+)", text)):
                with self.subTest(doc=path.name, flag=flag):
                    self.assertIn(flag, every_flag)

    @staticmethod
    def all_parsers(parser: argparse.ArgumentParser) -> list[argparse.ArgumentParser]:
        found = [parser]
        for action in parser._actions:  # noqa: SLF001 - argparse has no public walk
            if isinstance(action.choices, dict):
                for sub in action.choices.values():
                    found += DocumentedCommandsRun.all_parsers(sub)
        return found


if __name__ == "__main__":
    unittest.main()
