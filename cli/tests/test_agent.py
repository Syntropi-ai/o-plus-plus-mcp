"""opp agent mcp (stdio proxy) and opp agent run --on-event."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

from opp_client import PROTOCOL_VERSION, OppTransportError, Transport
from opp_client.errors import tool_error_from_jsonrpc

from opp_cli._client import OppToolError
from opp_cli.agent import CommandFailed, CursorBusy, EventRunner, cursor_path, lock_cursor, serve_stdio, state_dir
from opp_cli.main import parser

from .fake_server import FakeServer, FakeTransport


class StdioProxyTests(unittest.TestCase):
    def exchange(self, *messages, call_raw=None):
        out = io.StringIO()
        tools = [{"name": "space_list", "inputSchema": {"type": "object"}}]
        serve_stdio("example-app", cast(Transport, SimpleNamespace(instructions=None)), stdin=[json.dumps(m) + "\n" for m in messages], stdout=out,
                    list_tools_fn=lambda _t: tools,
                    call_raw_fn=call_raw or (lambda _t, name, args: {"content": [], "structuredContent": {"tool": name}}))
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_initialize_list_and_call(self):
        replies = self.exchange(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "space_list", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4], "notifications get no reply")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "opp-agent-example-app")
        self.assertEqual(replies[1]["result"]["tools"][0]["name"], "space_list")
        self.assertEqual(replies[2]["result"]["structuredContent"], {"tool": "space_list"})
        self.assertEqual(replies[3]["error"]["code"], -32601)

    def test_initialize_speaks_the_upstream_version_and_forwards_instructions(self):
        class Upstream(Transport):
            """The real client transport; opening the session is where the server's instructions arrive."""

            def list_tools(self):
                self.instructions = "Use O++ for shared memory."
                return []

        upstream = Upstream("https://opp.example/mcp")
        self.assertIsNone(upstream.instructions, "nothing until the upstream session opens")
        out = io.StringIO()
        serve_stdio("example-app", upstream, stdin=[json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                        "params": {"protocolVersion": "1999-01-01"}}) + "\n"],
                    stdout=out)
        result = json.loads(out.getvalue())["result"]
        self.assertEqual(result["protocolVersion"], PROTOCOL_VERSION, "never echoes a version it can't speak")
        self.assertEqual(result["instructions"], "Use O++ for shared memory.")

    def test_initialize_without_instructions_leaves_them_out(self):
        class Upstream(Transport):
            def list_tools(self):
                return []

        out = io.StringIO()
        serve_stdio("example-app", Upstream("https://opp.example/mcp"),
                    stdin=['{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}\n'], stdout=out)
        self.assertNotIn("instructions", json.loads(out.getvalue())["result"])

    def test_tool_error_results_pass_through_unchanged(self):
        error_result = {"content": [{"type": "text", "text": "no"}], "isError": True,
                        "structuredContent": {"error": {"code": "person_required"}}}
        reply = self.exchange({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                               "params": {"name": "agent_grant_set", "arguments": {}}},
                              call_raw=lambda _t, _n, _a: error_result)[0]
        self.assertEqual(reply["result"], error_result)

    def test_jsonrpc_errors_are_forwarded_with_code_and_data(self):
        def refuse(_t, _name, _args):
            raise tool_error_from_jsonrpc({"code": -32029, "message": "Too many requests",
                                           "data": {"retry_after_seconds": 7}})

        reply = self.exchange({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                               "params": {"name": "space_list", "arguments": {}}}, call_raw=refuse)[0]
        self.assertEqual(reply["error"], {"code": -32029, "message": "Too many requests",
                                          "data": {"retry_after_seconds": 7}})

    def test_transport_failures_become_internal_errors_with_retry_data(self):
        def fail(_t, _name, _args):
            raise OppTransportError("rate_limited", "O++ returned HTTP 429.", status=429, retryable=True, retry_after=3)

        reply = self.exchange({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                               "params": {"name": "space_list", "arguments": {}}}, call_raw=fail)[0]
        self.assertEqual(reply["error"]["code"], -32603)
        self.assertEqual(reply["error"]["data"], {"code": "rate_limited", "retryable": True, "retry_after_seconds": 3})

    def test_bad_lines_get_errors_and_the_proxy_keeps_serving(self):
        out = io.StringIO()
        serve_stdio("example-app", cast(Transport, SimpleNamespace(instructions=None)), stdin=["[1, 2]\n", "not json\n", '{"jsonrpc": "2.0", "id": 3, "method": "tools/call"}\n',
                                           '{"jsonrpc": "2.0", "id": 4, "method": "ping"}\n'],
                    stdout=out, list_tools_fn=lambda _t: [])
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r.get("error", {}).get("code") for r in replies], [-32600, -32700, -32602, None])
        self.assertEqual(replies[3], {"jsonrpc": "2.0", "id": 4, "result": {}})


class Completed:
    def __init__(self, returncode):
        self.returncode = returncode


MENTION, FOLLOWED = "spaces.private_mention.created", "spaces.private_followed_threads.changed"
SERVER_URL = "https://agent.syntropi.ai/mcp"  # text only: no request leaves the test


class EventRunnerTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer(signed_in_agents=("example-app",))
        self.cursor = Path(tempfile.mkdtemp()) / "events-cursor"
        self.ran = []
        self.now = 1_797_037_200.0  # 2026-12-12T01:00Z, well before refresh_before (12-13 00:00Z)

    def runner(self, returncode=0, **kwargs):
        def run(command, shell, input, env):
            self.ran.append((json.loads(input), env["OPP_EVENT_NAME"], env["OPP_AGENT"]))
            return Completed(returncode)

        return EventRunner("example-app", FakeTransport(self.server, "example-app"), "claude -p 'check O++'", [MENTION, FOLLOWED],
                           self.cursor, out=io.StringIO(), run=run, clock=lambda: self.now, **kwargs)

    def pulls(self):
        return [args for _, tool, args in self.server.calls if tool == "space_pull_events"]

    def test_first_pull_catches_up_once_per_name_without_waiting(self):
        self.assertEqual(self.runner().poll_once(), 2)
        self.assertEqual([(r[0]["name"], r[0]["catch_up"]) for r in self.ran], [(MENTION, True), (FOLLOWED, True)])
        self.assertEqual((self.pulls()[0]["cursor"], self.pulls()[0]["wait_ms"]), (None, 0))
        subscribes = [args for _, tool, args in self.server.calls if tool == "space_set_event_subscription"]
        self.assertEqual([(s["name"], s["delivery"]) for s in subscribes], [(MENTION, {"mode": "pull"}), (FOLLOWED, {"mode": "pull"})])
        self.assertTrue(self.cursor.exists())

    def test_then_runs_only_for_changed_names_with_the_wake_on_stdin(self):
        runner = self.runner()
        runner.poll_once()
        self.ran.clear()
        self.assertEqual(runner.poll_once(), 0, "nothing changed")
        self.server.wake("example-app", FOLLOWED)
        self.assertEqual(runner.poll_once(), 1)
        wake, name, agent = self.ran[0]
        self.assertEqual((name, agent, wake["changed"], wake["catch_up"]), (FOLLOWED, "example-app", True, False))
        self.assertEqual(self.pulls()[-1]["wait_ms"], 25_000)
        self.assertEqual(self.pulls()[-1]["names"], [MENTION, FOLLOWED])

    def test_cursor_survives_a_restart(self):
        self.runner().poll_once()
        self.server.wake("example-app", MENTION)
        self.ran.clear()
        self.assertEqual(self.runner().poll_once(), 1, "a restarted runner resumes from the saved cursor, no catch-up")
        self.assertEqual(self.ran[0][0]["catch_up"], False)

    def test_an_edge_cut_retries_with_the_same_cursor(self):
        runner = self.runner()
        runner.poll_once()
        saved = self.cursor.read_text()
        self.server.wake("example-app", MENTION)
        self.server.cut_next_pull = True
        with self.assertRaises(OppTransportError):
            runner.poll_once()
        self.assertEqual(self.cursor.read_text(), saved)
        self.assertEqual(runner.poll_once(), 1, "the wake isn't lost")
        self.assertEqual(self.pulls()[-1]["cursor"], saved)

    def test_subscriptions_renew_only_before_refresh_before(self):
        runner = self.runner()
        runner.poll_once()
        count = lambda: len([c for c in self.server.calls if c[1] == "space_set_event_subscription"])
        before = count()
        runner.poll_once()
        self.assertEqual(count(), before)
        self.now = 1_797_120_000.0  # 2026-12-13T00:00Z: inside the renewal margin
        self.server.refresh_before = "2026-12-14T00:00:00.000Z"
        runner.poll_once()
        self.assertEqual(count(), before + 2)

    def test_an_unsubscribed_event_is_set_again_then_read(self):
        runner = self.runner()
        runner.poll_once()
        self.ran.clear()
        self.server.expire("example-app", FOLLOWED)
        sets = lambda: [a["name"] for _, tool, a in self.server.calls if tool == "space_set_event_subscription"]
        before = len(sets())
        self.assertEqual(runner.poll_once(), 1)
        self.assertEqual(sets()[before:], [FOLLOWED])
        self.assertEqual((self.ran[0][1], self.ran[0][0]["catch_up"]), (FOLLOWED, True))
        self.server.wake("example-app", FOLLOWED)
        self.ran.clear()
        self.assertEqual(runner.poll_once(), 1, "wakes arrive again after the re-subscribe")
        self.assertEqual(self.ran[0][0]["catch_up"], False)

    def test_a_failed_command_keeps_the_cursor_by_default(self):
        self.runner().poll_once()
        saved = self.cursor.read_text()
        self.server.wake("example-app", MENTION)
        with self.assertRaises(CommandFailed) as failure:
            self.runner(returncode=1).poll_once()
        self.assertEqual(failure.exception.names, [MENTION])
        self.assertEqual(self.cursor.read_text(), saved)
        self.ran.clear()
        self.assertEqual(self.runner().poll_once(), 1, "the same wake comes back")
        self.assertEqual(self.ran[0][1], MENTION)

    def test_skip_failed_moves_past_the_page(self):
        self.runner().poll_once()
        saved = self.cursor.read_text()
        self.server.wake("example-app", MENTION)
        self.runner(returncode=1, skip_failed=True).poll_once()
        self.assertNotEqual(self.cursor.read_text(), saved)

    def test_run_forever_backs_off_and_retries_the_same_page(self):
        self.runner().poll_once()
        self.server.wake("example-app", MENTION)
        outcomes, sleeps = iter([1, 1, 0]), []

        def run(command, shell, input, env):
            self.ran.append(json.loads(input)["name"])
            return Completed(next(outcomes))

        def sleep(seconds):
            sleeps.append(seconds)

        runner = EventRunner("example-app", FakeTransport(self.server, "example-app"), "x", [MENTION, FOLLOWED], self.cursor,
                             out=io.StringIO(), run=run, clock=lambda: self.now, sleep=sleep)
        self.ran.clear()
        pulls, real_poll = [], runner.poll_once

        def counted():
            pulls.append(1)
            if len(pulls) > 3:
                raise KeyboardInterrupt  # end the loop for the test
            return real_poll()

        runner.poll_once = counted
        with self.assertRaises(KeyboardInterrupt):
            runner.run_forever()
        self.assertEqual(self.ran, [MENTION, MENTION, MENTION], "the failed wake is retried until it succeeds")
        self.assertEqual(sleeps, [1.0, 2.0], "with backoff")

    def test_a_rate_limit_waits_exactly_retry_after_on_the_same_cursor_without_growing_the_backoff(self):
        self.runner().poll_once()
        self.server.wake("example-app", MENTION)
        self.server.pull_errors = [OppToolError("rate_limited", "slow down", retryable=True, retry_after=7),
                                   OppToolError("rate_limited", "slow down", retryable=True, retry_after=7),
                                   OppTransportError("timeout", "the edge closed the request", retryable=True)]
        sleeps: list[float] = []
        runner = self.runner(sleep=sleeps.append)
        self.server.pull_cursors.clear()
        pulls, real_poll = [], runner.poll_once

        def counted():
            pulls.append(1)
            if len(pulls) > 4:
                raise KeyboardInterrupt
            return real_poll()

        runner.poll_once = counted
        with self.assertRaises(KeyboardInterrupt):
            runner.run_forever()
        self.assertEqual(sleeps, [7, 7, 1.0], "exactly retry_after, then the backoff starts at 1 s for other failures")
        self.assertEqual(len(set(self.server.pull_cursors)), 1, "every retry pulls the same cursor")
        self.assertEqual(self.ran[-1][1], MENTION)

    def test_a_wait_time_sleep_cant_use_never_stops_the_runner(self):
        """A wait of -1 or 1e999, a Retry-After of inf or nan, and a tool error's Infinity each ended run_forever
        with a bare ValueError or OverflowError. Each now pulls again after a wait time.sleep accepts."""
        import json
        from opp_client import _http
        from opp_client.auth import _auth_response
        from opp_client.errors import tool_error_from_payload

        def token_429(body: bytes, headers: dict) -> OppTransportError:
            try:
                _auth_response(_http.HttpResponse(429, headers, body), "Agent token exchange")
            except OppTransportError as error:
                return error
            raise AssertionError("a 429 is an error")

        self.runner().poll_once()
        self.server.wake("example-app", MENTION)
        self.server.pull_errors = [
            token_429(b'{"error": "rate_limited", "retry_after": -1}', {}),
            token_429(b'{"error": "rate_limited", "retry_after": 1e999}', {}),
            token_429(b"", {"retry-after": "inf"}),
            token_429(b"", {"retry-after": "nan"}),
            tool_error_from_payload(json.loads('{"error": {"code": "rate_limited", "retryable": true, '
                                               '"retry_after_seconds": Infinity}}')),
        ]
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            if not 0 < seconds <= 3600:  # time.sleep raises ValueError or OverflowError for these
                raise ValueError(f"sleep length {seconds!r}")
            sleeps.append(seconds)

        runner = self.runner(sleep=sleep)
        pulls, real_poll = [], runner.poll_once

        def counted():
            pulls.append(1)
            if len(pulls) > 6:
                raise KeyboardInterrupt
            return real_poll()

        runner.poll_once = counted
        with self.assertRaises(KeyboardInterrupt):
            runner.run_forever()
        self.assertEqual(sleeps, [1.0, 3600.0, 3600.0, 2.0, 3600.0], "no usable wait: the backoff; an infinite one: "
                                                                       "the longest wait a server can set")
        self.assertEqual(self.ran[-1][1], MENTION)

    def test_an_internal_error_during_the_pull_is_retried_with_backoff_and_other_refusals_stop(self):
        self.runner().poll_once()
        self.server.wake("example-app", MENTION)
        self.server.pull_errors = [OppToolError("internal_error", "datastore unavailable", retryable=False),
                                   OppToolError("internal_error", "datastore unavailable", retryable=False)]
        sleeps: list[float] = []
        runner = self.runner(sleep=sleeps.append)
        pulls, real_poll = [], runner.poll_once

        def counted():
            pulls.append(1)
            if len(pulls) > 3:
                raise KeyboardInterrupt
            return real_poll()

        runner.poll_once = counted
        with self.assertRaises(KeyboardInterrupt):
            runner.run_forever()
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertEqual(self.ran[-1][1], MENTION, "the wake survives the blip")
        self.server.pull_errors = [OppToolError("forbidden", "no access", retryable=False)]
        with self.assertRaises(OppToolError):
            self.runner(sleep=sleeps.append).run_forever()

    def test_one_runner_at_a_time_holds_a_cursor_and_saves_leave_no_temporary_files(self):
        lock = lock_cursor(self.cursor)
        with self.assertRaisesRegex(CursorBusy, "already uses this agent's cursor"):
            lock_cursor(self.cursor)
        runner = self.runner()
        runner.poll_once()
        self.server.wake("example-app", MENTION)
        runner.poll_once()
        self.assertEqual(sorted(p.name for p in self.cursor.parent.iterdir()), ["events-cursor", "events-cursor.lock"])
        lock.close()
        lock_cursor(self.cursor).close()

    def test_a_repeated_event_name_is_pulled_once(self):
        with self.assertRaises(OppToolError):
            FakeTransport(self.server, "example-app").call_tool("space_pull_events", {"names": [MENTION, MENTION], "cursor": None,
                                                                              "wait_ms": 0})
        runner = EventRunner("example-app", FakeTransport(self.server, "example-app"), "true", [MENTION, FOLLOWED, MENTION], self.cursor,
                             out=io.StringIO(), run=lambda *a, **k: Completed(0), clock=lambda: self.now)
        self.assertEqual(runner.poll_once(), 2)

    def test_each_event_set_keeps_its_own_cursor(self):
        with mock.patch.dict("os.environ", {"XDG_STATE_HOME": "/state"}):
            both = cursor_path(SERVER_URL, "example-app", [MENTION, FOLLOWED])
            same = cursor_path(SERVER_URL, "example-app", [FOLLOWED, MENTION, MENTION])
            mentions = cursor_path(SERVER_URL, "example-app", [MENTION])
        self.assertEqual(both, same, "order and repeats don't matter")
        self.assertNotEqual(both, mentions)
        self.assertEqual(both.parent, Path("/state/opp/agent.syntropi.ai/agents/example-app"))

    def test_a_pull_never_asks_for_more_than_the_servers_25_s(self):
        runner = self.runner()
        for _ in range(3):
            runner.poll_once()
            self.server.wake("example-app", MENTION)
        waits = [args["wait_ms"] for args in self.pulls()]
        self.assertTrue(waits and max(waits) <= 25_000, waits)
        self.assertIn(25_000, waits)

    def test_events_go_through_the_generated_client_which_checks_names_before_sending(self):
        from opp_client import InputValidationError
        runner = EventRunner("example-app", FakeTransport(self.server, "example-app"), "true", ["spaces.no_such_event"], self.cursor,
                             out=io.StringIO(), run=lambda *a, **k: Completed(0), clock=lambda: self.now)
        with self.assertRaises(InputValidationError):
            runner.poll_once()
        self.assertEqual(self.server.calls, [], "nothing was sent")

    def test_events_calls_are_marked_safe_to_retry(self):
        self.runner().poll_once()
        flags = {flag for name, flag in self.server.idempotent_flags
                 if name in ("space_set_event_subscription", "space_pull_events")}
        self.assertEqual(flags, {True})

    def test_state_is_kept_per_server_host(self):
        with mock.patch.dict("os.environ", {"XDG_STATE_HOME": "/state"}):
            other = state_dir("https://other.example/mcp", "example-app")
            prod = state_dir(SERVER_URL, "example-app")
        self.assertNotEqual(other, prod)
        self.assertEqual(prod, Path("/state/opp/agent.syntropi.ai/agents/example-app"))

    def test_stop_on_error_exits_and_keeps_the_wake_for_next_time(self):
        self.runner().poll_once()
        saved = self.cursor.read_text()
        self.server.wake("example-app", MENTION)
        with self.assertRaises(SystemExit) as stopped:
            self.runner(returncode=7, stop_on_error=True).poll_once()
        self.assertEqual(stopped.exception.code, 7)
        self.assertEqual(self.cursor.read_text(), saved, "the failed wake will be delivered again")

    def test_a_real_shell_command_receives_the_wake(self):
        target = Path(tempfile.mkdtemp()) / "seen.json"
        runner = EventRunner("example-app", FakeTransport(self.server, "example-app"), f"cat >> {target}", [MENTION], self.cursor,
                             out=io.StringIO(), run=subprocess.run)
        runner.poll_once()
        self.assertIn(MENTION, target.read_text())


class CommandLineTests(unittest.TestCase):
    def test_the_commands_exist(self):
        cli = parser()
        args = cli.parse_args(["agent", "run", "example-app", "--on-event", "codex exec resume --last", "--once"])
        self.assertEqual((args.name, args.on_event, args.once), ("example-app", "codex exec resume --last", True))
        self.assertEqual(cli.parse_args(["agent", "mcp", "example-app"]).name, "example-app")
        self.assertEqual(cli.parse_args(["agent", "login", "example-app"]).name, "example-app")
        self.assertEqual(cli.parse_args(["apply", "setup.yaml", "--var", "A=b"]).var, ["A=b"])
        self.assertEqual(cli.parse_args(["approve", "examples/starter.yaml", "--var", "A=b"]).file, "examples/starter.yaml")


if __name__ == "__main__":
    unittest.main()
