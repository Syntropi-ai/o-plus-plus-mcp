"""Behaviour tests for the O++ client transport and auth against a local fake server.

Run from client/python:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_server import FakeOpp, FakeServer, fake_jwt  # noqa: E402
from opp_client import (AgentCredentialAuth, CredentialStore, DeviceCodeAuth, OppAuthError,  # noqa: E402
                        OppToolError, OppTransportError, StaticTokenAuth, Transport)


class Clock:
    """A fake clock whose sleep advances time instantly and records each wait."""

    def __init__(self) -> None:
        self.now = time.time()
        self.sleeps: list = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeServer().__enter__()
        self.addCleanup(self.server.__exit__)
        self.state: FakeOpp = self.server.state
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()

    def transport(self, auth=None, **kw) -> Transport:
        kw.setdefault("sleep", self.clock.sleep)
        kw.setdefault("rand", lambda: 0.5)
        return Transport(self.server.url, auth, **kw)


class SessionAndPagingTests(Base):
    def test_initializes_once_and_sends_session_id(self) -> None:
        self.state.tools["echo"] = lambda args, i: FakeOpp.ok({"echo": args})
        t = self.transport(StaticTokenAuth("good-token"))
        self.assertEqual(t.call_tool("echo", {"x": 1}), {"echo": {"x": 1}})
        self.assertEqual(t.call_tool("echo", {"x": 2}), {"echo": {"x": 2}})
        self.assertEqual(self.state.initialize_count, 1)
        self.assertEqual(t.server_info, {"name": "fake-opp", "version": "1"})
        self.assertEqual(t.instructions, "Use knowledge_search first.")

    def test_reinitializes_once_when_the_server_forgets_the_session(self) -> None:
        self.state.tools["echo"] = lambda args, i: FakeOpp.ok({"ok": True})
        t = self.transport()
        t.call_tool("echo", {})
        self.state.sessions.clear()
        self.assertEqual(t.call_tool("echo", {}), {"ok": True})
        self.assertEqual(self.state.initialize_count, 2)

    def test_reads_the_response_out_of_an_event_stream(self) -> None:
        self.state.sse = True
        self.state.tools["echo"] = lambda args, i: FakeOpp.ok({"sse": True})
        self.assertEqual(self.transport().call_tool("echo", {}), {"sse": True})

    def test_lists_tools_across_pages(self) -> None:
        self.assertEqual([tool["name"] for tool in self.transport().list_tools()], ["a", "b"])

    def test_paginate_follows_cursor_and_stops_when_has_more_is_false(self) -> None:
        pages = {None: (["a", "b"], "c1", True), "c1": (["c"], "c2", True), "c2": (["d"], "c2", False)}

        def handler(args, i):
            items, nxt, more = pages[args.get("cursor")]
            return FakeOpp.ok({"items": items, "next_cursor": nxt, "has_more": more})
        self.state.tools["space_read_thread"] = handler
        items = list(self.transport().paginate("space_read_thread", {"thread_id": "t"}, items_field="items"))
        self.assertEqual(items, ["a", "b", "c", "d"])
        self.assertEqual([c["arguments"].get("cursor") for c in self.state.calls], [None, "c1", "c2"])
        self.assertTrue(all(c["arguments"]["thread_id"] == "t" for c in self.state.calls))

    def test_paginate_stops_when_the_cursor_stops_moving(self) -> None:
        self.state.tools["list"] = lambda args, i: FakeOpp.ok({"rows": [i], "next_cursor": "same"})
        pages = list(self.transport().paginate("list", {}))
        self.assertEqual(len(pages), 2)


class RetryTests(Base):
    def test_retries_a_retryable_tool_error_with_the_same_idempotency_key(self) -> None:
        def handler(args, i):
            if i < 2:
                return FakeOpp.tool_error("rate_limited", "slow down", retryable=True, retry_after_seconds=3)
            return FakeOpp.ok({"posted": True})
        self.state.tools["space_post"] = handler
        out = self.transport().call_tool("space_post", {"body": "hi", "idempotency_key": "key-12345678"})
        self.assertEqual(out, {"posted": True})
        self.assertEqual([c["arguments"]["idempotency_key"] for c in self.state.calls], ["key-12345678"] * 3)
        self.assertEqual(len(self.clock.sleeps), 2)
        self.assertTrue(all(s >= 3 for s in self.clock.sleeps), self.clock.sleeps)

    def test_content_key_conflict_is_retried_with_the_same_key(self) -> None:
        def handler(args, i):
            if i == 0:
                return FakeOpp.tool_error("content_key_conflict", "in flight", retryable=True, reuse_idempotency_key=True)
            return FakeOpp.ok({"created": True})
        self.state.tools["knowledge_create"] = handler
        self.transport().call_tool("knowledge_create", {"idempotency_key": "k-abcdefgh"})
        self.assertEqual([c["arguments"]["idempotency_key"] for c in self.state.calls], ["k-abcdefgh"] * 2)

    def test_does_not_retry_a_non_retryable_tool_error(self) -> None:
        self.state.tools["space_get"] = lambda args, i: FakeOpp.tool_error("not_found", "No such Space.")
        with self.assertRaises(OppToolError) as ctx:
            self.transport().call_tool("space_get", {"space_id": "s_x"})
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("not_found", False))
        self.assertEqual(len(self.state.calls), 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_gives_up_after_max_attempts(self) -> None:
        self.state.tools["t"] = lambda args, i: FakeOpp.tool_error("rate_limited", "x", retryable=True, retry_after_seconds=1)
        with self.assertRaises(OppToolError) as ctx:
            self.transport(max_attempts=3).call_tool("t", {"idempotency_key": "kkkkkkkk"})
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(len(self.state.calls), 3)

    def test_raises_rather_than_waiting_longer_than_max_retry_wait(self) -> None:
        self.state.tools["t"] = lambda args, i: FakeOpp.tool_error("rate_limited", "x", retryable=True, retry_after_seconds=3600)
        with self.assertRaises(OppToolError) as ctx:
            self.transport().call_tool("t", {})
        self.assertEqual(ctx.exception.retry_after, 3600)
        self.assertEqual(len(self.state.calls), 1)

    def test_server_error_on_a_write_without_a_key_is_not_retried(self) -> None:
        self.state.tools["space_post"] = lambda args, i: (503, {}, {"error": {"code": "unavailable", "message": "x"}})
        with self.assertRaises(OppTransportError) as ctx:
            self.transport().call_tool("space_post", {"body": "hi"})
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(len(self.state.calls), 1)

    def test_server_error_with_an_idempotency_key_is_retried_with_backoff(self) -> None:
        self.state.tools["space_post"] = lambda args, i: (503, {}, b"") if i < 2 else FakeOpp.ok({"ok": True})
        out = self.transport().call_tool("space_post", {"body": "hi", "idempotency_key": "same-key-1"})
        self.assertEqual(out, {"ok": True})
        self.assertEqual({c["arguments"]["idempotency_key"] for c in self.state.calls}, {"same-key-1"})
        self.assertEqual(self.clock.sleeps, [0.375, 0.75])  # equal jitter with rand=0.5: 0.5*(.5+.25), 1*(.5+.25)

    def test_read_marked_idempotent_is_retried_after_server_error(self) -> None:
        self.state.tools["knowledge_search"] = lambda args, i: (502, {}, b"") if i == 0 else FakeOpp.ok({"results": []})
        self.assertEqual(self.transport().call_tool("knowledge_search", {"query": "q"}, idempotent=True), {"results": []})

    def test_http_429_is_retried_after_retry_after(self) -> None:
        self.state.tools["t"] = lambda args, i: (429, {"Retry-After": "7"}, b"") if i == 0 else FakeOpp.ok({"ok": 1})
        self.assertEqual(self.transport().call_tool("t", {}), {"ok": 1})
        self.assertEqual(self.clock.sleeps, [7.0])

    def test_jsonrpc_error_is_a_tool_error_that_keeps_the_raw_code(self) -> None:
        with self.assertRaises(OppToolError) as ctx:
            self.transport().call_tool("missing_tool", {})
        self.assertEqual(ctx.exception.code, "invalid_params")
        self.assertEqual(ctx.exception.details["jsonrpc_code"], -32602)

    def test_a_write_whose_key_is_none_or_empty_is_not_retried(self) -> None:
        self.state.tools["dm_send"] = lambda args, i: (503, {}, b"")
        t = self.transport()
        for key in (None, ""):
            self.state.calls.clear()
            with self.assertRaises(OppTransportError):
                t.call_tool("dm_send", {"body": "hi", "idempotency_key": key})
            self.assertEqual(len(self.state.calls), 1, key)
            with self.assertRaises(OppTransportError):
                t.request("tools/call", {"name": "dm_send", "arguments": {"idempotency_key": key}})
            self.assertEqual(len(self.state.calls), 2, key)
        self.assertEqual(self.clock.sleeps, [])


class AuthTests(Base):
    def device_auth(self, **kw) -> DeviceCodeAuth:
        prompts = kw.pop("prompts", [])
        return DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name), clock=self.clock.time,
                              sleep=self.clock.sleep, on_prompt=lambda *a: prompts.append(a), **kw)

    def test_static_token_401_raises_after_no_refresh(self) -> None:
        self.state.tools["t"] = lambda args, i: FakeOpp.ok({})
        with self.assertRaises(OppAuthError) as ctx:
            self.transport(StaticTokenAuth("revoked")).call_tool("t", {})
        self.assertEqual(ctx.exception.code, "unauthorized")
        self.assertIn("resource_metadata", ctx.exception.details)

    def test_device_code_polls_through_pending_and_slow_down(self) -> None:
        self.state.device_script = [{"error": "authorization_pending"}, {"error": "slow_down"},
                                    {"error": "authorization_pending"},
                                    {"access_token": "access-0", "refresh_token": "refresh-0"}]
        prompts: list = []
        auth = self.device_auth(prompts=prompts)
        status = auth.login()
        self.assertTrue(status["signed_in"])
        self.assertEqual(self.clock.sleeps, [1.0, 1.0, 6.0, 6.0])
        self.assertEqual(prompts, [(f"{self.server.base}/device", "ABCD-EFGH", None)])
        self.assertEqual(auth.token(), "access-0")
        polls = [r for r in self.state.token_requests if r["grant_type"].endswith("device_code")]
        self.assertEqual(len(polls), 4)
        self.assertTrue(all(p["resource"] == self.server.url for p in polls))

    def test_device_code_expired_token_raises(self) -> None:
        self.state.device_script = [{"error": "authorization_pending"}, {"error": "expired_token"}]
        with self.assertRaises(OppAuthError) as ctx:
            self.device_auth().login()
        self.assertEqual(ctx.exception.code, "expired_token")
        self.assertFalse(self.device_auth().status()["signed_in"])

    def test_device_code_access_denied_raises(self) -> None:
        self.state.device_script = [{"error": "access_denied"}]
        with self.assertRaises(OppAuthError) as ctx:
            self.device_auth().login()
        self.assertEqual(ctx.exception.code, "access_denied")

    def test_default_prompt_prints_url_and_code_but_no_secret(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        err = io.StringIO()
        with redirect_stderr(err):
            DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name), clock=self.clock.time,
                           sleep=self.clock.sleep).login()
        out = err.getvalue()
        self.assertIn(f"{self.server.base}/device", out)
        self.assertIn("ABCD-EFGH", out)
        for secret in ("secret-device-code", "access-0", "refresh-0"):
            self.assertNotIn(secret, out)

    def test_token_file_is_0600_in_a_0700_directory(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        path = auth.store.path
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        self.assertIn("127.0.0.1_", path.parent.name)  # per resource host: QA and Production never share
        leftovers = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_refreshes_once_on_401_and_persists_the_rotated_refresh_token(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.state.tools["t"] = lambda args, i: FakeOpp.ok({"ok": True})
        self.state.valid_tokens.discard("access-0")  # server-side revocation of a still-unexpired token
        self.assertEqual(self.transport(auth).call_tool("t", {}), {"ok": True})
        refreshes = [r for r in self.state.token_requests if r["grant_type"] == "refresh_token"]
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(auth.store.read()["refresh_token"], "refresh-1")
        self.assertEqual(self.state.calls[-1]["token"], "access-1")

    def test_refreshes_before_expiry_without_a_401(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.clock.now += 290  # within the 60 s margin of the 300 s lifetime
        self.assertEqual(auth.token(), "access-1")

    def test_second_401_after_refresh_is_an_auth_error(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.state.http_script = [(401, {}, {"error": {"code": "unauthorized", "message": "x"}})] * 3
        with self.assertRaises(OppAuthError):
            self.transport(auth).call_tool("t", {})
        refreshes = [r for r in self.state.token_requests if r["grant_type"] == "refresh_token"]
        self.assertEqual(len(refreshes), 1)

    def test_revoked_refresh_token_asks_to_sign_in_again(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.state.refresh_counter = 5  # the server no longer accepts refresh-0
        with self.assertRaises(OppAuthError) as ctx:
            auth.token(force_refresh=True)
        self.assertEqual(ctx.exception.code, "not_signed_in")

    def test_not_signed_in(self) -> None:
        with self.assertRaises(OppAuthError) as ctx:
            self.device_auth().token()
        self.assertEqual(ctx.exception.code, "not_signed_in")

    def test_agent_registration_exchanges_and_keeps_access_tokens_in_memory(self) -> None:
        auth = AgentCredentialAuth(self.server.url, config_dir=Path(self.tmp.name), clock=self.clock.time)
        status = auth.register()
        self.assertEqual((status["registered"], status["claimed"]), (True, False))
        self.assertEqual(auth.register()["registered"], True)  # reuse, no second registration
        self.assertEqual(len(self.state.identity_requests), 1)
        self.state.tools["t"] = lambda args, i: FakeOpp.ok({"ok": True})
        self.transport(auth).call_tool("t", {})
        exchange = [r for r in self.state.token_requests if r["grant_type"].endswith("jwt-bearer")]
        self.assertEqual(len(exchange), 1)
        self.assertEqual(exchange[0]["resource"], self.server.url)
        saved = auth.store.read()
        self.assertNotIn("access_token", str(saved))
        self.assertEqual(stat.S_IMODE(os.stat(auth.store.path).st_mode), 0o600)

    def test_agent_refreshes_a_claimed_assertion_near_expiry(self) -> None:
        store = CredentialStore.for_resource(self.server.url, "agent", Path(self.tmp.name))
        store.write({"kind": "agent", "resource": self.server.url, "issuer": self.server.base,
                     "token_endpoint": f"{self.server.base}/oauth2/token",
                     "identity_endpoint": f"{self.server.base}/agent/identity",
                     "registration": {"identity": {"assertion": fake_jwt(self.clock.now + 30),
                                                   "refresh_token": {"value": "agent-refresh-0"}}},
                     "claimed": True})
        auth = AgentCredentialAuth(self.server.url, store=store, clock=self.clock.time)
        self.assertTrue(auth.token().startswith("agent-access-"))
        self.assertEqual(self.state.identity_requests, [{"type": "refresh", "refresh_token": "agent-refresh-0"}])
        self.assertEqual(store.read()["registration"]["identity"]["refresh_token"]["value"], "agent-refresh-1")

    def test_agent_with_an_expired_unrefreshable_assertion_must_register_again(self) -> None:
        store = CredentialStore.for_resource(self.server.url, "agent", Path(self.tmp.name))
        store.write({"kind": "agent", "resource": self.server.url, "token_endpoint": "x", "identity_endpoint": "y",
                     "registration": {"identity": {"assertion": fake_jwt(self.clock.now - 10)}}})
        with self.assertRaises(OppAuthError) as ctx:
            AgentCredentialAuth(self.server.url, store=store, clock=self.clock.time).token()
        self.assertEqual(ctx.exception.code, "expired_assertion")


class HardeningTests(Base):
    """Review fixes on #12: S11 lock and refresh-token guard, device-poll resilience, https, list_tools guard."""

    def device_auth(self) -> DeviceCodeAuth:
        return DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name), clock=self.clock.time,
                              sleep=self.clock.sleep, on_prompt=lambda *a: None)

    def test_device_polling_keeps_going_through_429_5xx(self) -> None:
        self.state.device_script = [{"status": 503}, {"status": 429, "headers": {"Retry-After": "7"}},
                                    {"status": 429}, {"error": "authorization_pending"},
                                    {"access_token": "access-0", "refresh_token": "refresh-0"}]
        self.assertTrue(self.device_auth().login()["signed_in"])
        # 503: keep the interval; 429 + Retry-After: wait 7 s once; 429 without it: slow down by 5 s for good.
        self.assertEqual(self.clock.sleeps, [1.0, 1.0, 7.0, 6.0, 6.0])

    def test_concurrent_slow_refreshes_never_sign_the_user_out(self) -> None:
        import threading
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        self.device_auth().login()
        self.state.refresh_delay = 0.4
        results: list = []
        errors: list = []

        def refresh() -> None:
            try:
                results.append(DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name)).token(force_refresh=True))
            except Exception as exc:  # pragma: no cover - the failure being tested for
                errors.append(exc)
        threads = [threading.Thread(target=refresh) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ["access-1", "access-2", "access-3"])  # serialized, each on the latest token
        self.assertEqual(self.device_auth().store.read()["refresh_token"], "refresh-3")

    def test_a_refused_refresh_token_rotated_by_another_writer_is_not_forgotten(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.state.refresh_counter = 1  # the server now expects refresh-1 ...
        store = auth.store

        def other_writer(form) -> None:  # ... which another sign-in just saved, without the lock
            if form["refresh_token"] == "refresh-0":
                store.write({**store.read(), "refresh_token": "refresh-1"})
        self.state.on_refresh = other_writer
        self.assertEqual(auth.token(force_refresh=True), "access-2")
        self.assertEqual(store.read()["refresh_token"], "refresh-2")

    def test_only_one_contender_takes_over_a_stale_lock(self) -> None:
        import threading
        store_path = Path(self.tmp.name) / "credentials" / "x" / "default.json"
        first = CredentialStore(store_path, stale=0.2, renew=0.05)
        first._ensure_dir()
        first.lock_path.write_text("dead-process-nonce")
        old = time.time() - 60
        os.utime(first.lock_path, (old, old))
        inside: list = []
        overlaps: list = []

        def contend() -> None:
            with CredentialStore(store_path, stale=0.2, renew=0.05).locked():
                inside.append(1)
                if len(inside) > 1:
                    overlaps.append(len(inside))
                time.sleep(0.05)
                inside.pop()
        threads = [threading.Thread(target=contend) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(overlaps, [])
        self.assertFalse(first.lock_path.exists())
        self.assertEqual([p.name for p in first.lock_path.parent.iterdir() if ".stale." in p.name], [])

    def test_a_held_lock_is_renewed_and_not_taken_over(self) -> None:
        import threading
        store_path = Path(self.tmp.name) / "credentials" / "x" / "default.json"
        events: list = []
        held = threading.Event()

        def holder() -> None:
            with CredentialStore(store_path, stale=0.15, renew=0.03).locked():
                held.set()
                time.sleep(0.6)  # four stale periods
                events.append("holder-done")
        thread = threading.Thread(target=holder)
        thread.start()
        held.wait()
        with CredentialStore(store_path, stale=0.15, renew=0.03).locked():
            events.append("contender-in")
        thread.join()
        self.assertEqual(events, ["holder-done", "contender-in"])

    def test_requires_https_except_for_localhost(self) -> None:
        from opp_client.auth import discover
        with self.assertRaises(OppAuthError) as ctx:
            Transport("http://qa.agent.example/mcp")
        self.assertEqual(ctx.exception.code, "insecure_url")
        Transport("http://localhost:8080/mcp")
        self.state.issuer_override = "http://auth.example"
        with self.assertRaises(OppAuthError) as ctx:
            discover(self.server.url)
        self.assertEqual(ctx.exception.code, "insecure_url")

    def test_list_tools_stops_on_a_repeated_cursor(self) -> None:
        self.state.tools_list_loop = True
        self.assertEqual(len(self.transport().list_tools()), 2)


class ClientContractTests(Base):
    """The names the generated client (tools.py) and the opp CLI rely on."""

    def test_raw_request_returns_results_unchanged_for_a_proxy(self) -> None:
        self.state.tools["space_get"] = lambda args, i: FakeOpp.tool_error("not_found", "No such Space.")
        t = self.transport()
        self.assertEqual([tool["name"] for tool in t.request("tools/list", {})["tools"]], ["a"])
        raw = t.request("tools/call", {"name": "space_get", "arguments": {"space_id": "s_x"}})
        self.assertTrue(raw["isError"])
        self.assertEqual(len(self.state.calls), 1)

    def test_generated_iterators_page_through_the_transport(self) -> None:
        from opp_client import OppTools
        pages = {None: (["e1", "e2"], "n1"), "n1": (["e3"], None)}

        def handler(args, i):
            entries, nxt = pages[args.get("cursor")]
            return FakeOpp.ok({"entries": [{"path": p} for p in entries], "next_cursor": nxt, "has_more": nxt is not None})
        self.state.tools["knowledge_list"] = handler
        tools = OppTools(self.transport())
        iterator = next(getattr(tools, n) for n in dir(tools) if n.startswith("iter_") and "knowledge_list" in n)
        self.assertEqual([e["path"] for e in iterator()], ["e1", "e2", "e3"])

    def test_agent_login_registers_claims_and_reports_a_credential(self) -> None:
        prompts: list = []
        codes = iter(["WRONG", "RIGHT-CODE"])
        auth = AgentCredentialAuth(self.server.url, agent_name="kit", config_dir=Path(self.tmp.name),
                                   clock=self.clock.time)
        self.assertFalse(auth.has_credential())
        err = io.StringIO()
        with redirect_stderr(err):
            status = auth.login(read_code=lambda prompt: next(codes), on_prompt=prompts.append)
        self.assertEqual((status["registered"], status["claimed"]), (True, True))
        self.assertTrue(auth.has_credential())
        self.assertEqual(prompts, [f"{self.server.base}/claim/abc"])
        self.assertIn("agent-kit", auth.store.path.name)
        for secret in ("claim-secret", "agent-refresh"):
            self.assertNotIn(secret, err.getvalue())
        self.assertEqual(auth.login()["claimed"], True)  # idempotent: no new registration or claim
        self.assertEqual(sum(1 for r in self.state.identity_requests if r.get("type") == "anonymous"), 1)
        self.state.tools["t"] = lambda args, i: FakeOpp.ok({"ok": True})
        self.assertEqual(self.transport(auth).call_tool("t", {}), {"ok": True})


if __name__ == "__main__":
    unittest.main()
