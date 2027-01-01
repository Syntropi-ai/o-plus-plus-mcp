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
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_server import FakeOpp, FakeServer, fake_jwt  # noqa: E402
from opp_client import (AgentCredentialAuth, CredentialStore, DeviceCodeAuth, OppAuthError,  # noqa: E402
                        OppError, OppToolError, OppTransportError, StaticTokenAuth, Transport)


def saved(store: CredentialStore) -> Dict[str, Any]:
    record = store.read()
    assert record is not None, f"{store.path} is missing"
    return record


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

    def test_a_write_that_may_have_run_is_not_marked_retryable(self) -> None:
        self.state.tools["space_post"] = lambda args, i: (503, {}, b"")
        with self.assertRaises(OppTransportError) as ctx:
            self.transport().call_tool("space_post", {"body": "hi"})
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("outcome_unknown", False))

    def test_a_connection_cut_mid_response_is_a_retryable_network_error(self) -> None:
        import http.client
        from unittest import mock
        from opp_client import _http
        with mock.patch.object(_http._OPENER, "open", side_effect=http.client.IncompleteRead(b"par")):
            with self.assertRaises(OppTransportError) as ctx:
                _http.request("POST", self.server.url)
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("network_error", True))

    def test_a_write_that_never_left_because_the_token_endpoint_is_down_stays_retryable(self) -> None:
        from unittest import mock
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name), clock=self.clock.time,
                              sleep=self.clock.sleep, on_prompt=lambda *a: None)
        auth.login()
        self.clock.now += 400  # the access token has expired
        failure = OppTransportError("network_error", "token endpoint down", retryable=True)
        with mock.patch("opp_client.auth._http.post_form", side_effect=failure):
            with self.assertRaises(OppTransportError) as ctx:
                self.transport(auth).call_tool("space_post", {"body": "hi"})
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("network_error", True))
        self.assertEqual(self.state.calls, [])

    def test_a_cut_error_body_is_a_retryable_network_error(self) -> None:
        import socket
        import threading
        from opp_client import _http
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def serve() -> None:
            conn, _ = listener.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 100\r\n\r\nshort")
        thread = threading.Thread(target=serve)
        thread.start()
        with self.assertRaises(OppTransportError) as ctx:
            _http.request("POST", f"http://127.0.0.1:{listener.getsockname()[1]}/mcp", body=b"{}")
        thread.join(10)
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("network_error", True))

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
        self.assertIn("127.0.0.1_", path.parent.name)  # per resource host: two servers never share a credential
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
        self.assertEqual(saved(auth.store)["refresh_token"], "refresh-1")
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
        # Recorded as refused (a hash, not a copy): signed out, and no request until a new sign-in.
        self.assertEqual(saved(auth.store)["refresh_token"], "refresh-0")
        self.assertNotIn("refresh-0", auth.store.refused_path.read_text())
        self.assertFalse(auth.has_credential())
        self.assertFalse(auth.status()["signed_in"])
        sent = len(self.state.token_requests)
        with self.assertRaises(OppAuthError) as ctx:
            auth.token()
        self.assertEqual(ctx.exception.code, "not_signed_in")
        self.assertEqual(len(self.state.token_requests), sent)
        self.state.device_script = [{"access_token": "access-new", "refresh_token": "refresh-new"}]
        auth.login()  # a new token no longer matches the marker
        self.assertTrue(auth.has_credential())
        self.assertEqual(auth.token(), "access-new")

    def test_a_renewed_sign_in_that_cannot_be_saved_is_kept_and_saved_later(self) -> None:
        from unittest import mock
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.clock.now += 290  # inside the expiry margin
        with mock.patch.object(CredentialStore, "write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OppAuthError) as ctx:
                auth.token()
            self.assertEqual(ctx.exception.code, "credentials_not_saved")
            self.assertIn(str(auth.store.path), ctx.exception.message)
            self.assertEqual(auth.token(), "access-1")  # still unsaved, but used from memory
            with self.assertRaises(OppAuthError):  # a second rotation while the disk still refuses
                auth.token(force_refresh=True)
            self.assertEqual(auth.token(), "access-2")
        self.assertEqual(saved(auth.store)["refresh_token"], "refresh-0")
        self.assertEqual(auth.token(), "access-2")  # the save is retried and now succeeds
        self.assertEqual(saved(auth.store)["refresh_token"], "refresh-2")
        refreshes = [r for r in self.state.token_requests if r["grant_type"] == "refresh_token"]
        self.assertEqual(len(refreshes), 2)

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
        self.assertTrue(str(auth.token()).startswith("agent-access-"))
        self.assertEqual(self.state.identity_requests, [{"type": "refresh", "refresh_token": "agent-refresh-0"}])
        self.assertEqual(saved(store)["registration"]["identity"]["refresh_token"]["value"], "agent-refresh-1")

    def _agent_store(self, assertion_exp: float) -> CredentialStore:
        store = CredentialStore.for_resource(self.server.url, "agent", Path(self.tmp.name))
        store.write({"kind": "agent", "resource": self.server.url, "issuer": self.server.base,
                     "token_endpoint": f"{self.server.base}/oauth2/token",
                     "identity_endpoint": f"{self.server.base}/agent/identity",
                     "registration": {"identity": {"assertion": fake_jwt(assertion_exp),
                                                   "refresh_token": {"value": "agent-refresh-0"}}},
                     "claimed": True})
        return store

    def test_an_agent_identity_renewed_while_the_disk_is_full_is_kept_and_saved_later(self) -> None:
        from unittest import mock
        store = self._agent_store(self.clock.now + 30)  # near expiry: the next call rotates the identity
        auth = AgentCredentialAuth(self.server.url, store=store, clock=self.clock.time)
        with mock.patch.object(CredentialStore, "write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OppAuthError) as ctx:
                auth.token()
            self.assertEqual(ctx.exception.code, "credentials_not_saved")
            self.assertIn(str(store.path), ctx.exception.message)
            self.assertTrue(str(auth.token()).startswith("agent-access-"))  # from memory
        self.assertTrue(str(auth.token()).startswith("agent-access-"))  # the disk recovered: one plain call saves
        self.assertEqual(saved(store)["registration"]["identity"]["refresh_token"]["value"], "agent-refresh-1")
        refreshes = [r for r in self.state.identity_requests if r["type"] == "refresh"]
        self.assertEqual(refreshes, [{"type": "refresh", "refresh_token": "agent-refresh-0"}])  # never resent

    def test_a_401_exchanges_the_current_agent_assertion_without_rotating_the_identity(self) -> None:
        store = self._agent_store(self.clock.now + 3600)
        auth = AgentCredentialAuth(self.server.url, store=store, clock=self.clock.time)
        auth.token()
        auth.token(force_refresh=True)
        self.assertEqual(self.state.identity_requests, [])
        exchanges = [r for r in self.state.token_requests if r["grant_type"].endswith("jwt-bearer")]
        self.assertEqual(len(exchanges), 2)

    def test_a_token_endpoint_failure_inside_the_margin_keeps_using_the_unexpired_token(self) -> None:
        from unittest import mock
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.clock.now += 290  # inside the refresh margin, still unexpired
        failure = OppTransportError("network_error", "down", retryable=True)
        with mock.patch("opp_client.auth._http.post_form", side_effect=failure):
            self.assertEqual(auth.token(), "access-0")
            with self.assertRaises(OppTransportError):
                auth.token(force_refresh=True)  # after a 401 the old token is no use
        self.clock.now += 20  # now expired
        with mock.patch("opp_client.auth._http.post_form", side_effect=failure):
            with self.assertRaises(OppTransportError):
                auth.token()

    def test_credentials_are_refused_in_a_directory_others_can_write(self) -> None:
        store = CredentialStore(Path(self.tmp.name) / "shared" / "x.json")
        store.path.parent.mkdir()
        os.chmod(store.path.parent, 0o777)
        from unittest import mock
        with mock.patch("os.chmod", side_effect=PermissionError(1, "not yours")):  # can't tighten it
            with self.assertRaises(OppAuthError) as ctx:
                store.write({"kind": "device"})
        self.assertEqual(ctx.exception.code, "credentials_dir_unsafe")

    def test_logout_removes_temp_files_and_a_failed_write_leaves_none(self) -> None:
        from unittest import mock
        store = CredentialStore(Path(self.tmp.name) / "c" / "x.json")
        store.write({"kind": "device"})
        leftover = store.path.with_name(".x.json.999.1.tmp")
        leftover.write_text("secret")  # as left by a killed writer
        with mock.patch("json.dump", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                store.write({"kind": "device", "refresh_token": "r"})
        self.assertEqual(sorted(p.name for p in store.path.parent.glob("*.tmp")), [".x.json.999.1.tmp"])
        store.delete()
        self.assertEqual(list(store.path.parent.glob(".x.json*")), [])

    def test_agent_with_an_expired_unrefreshable_assertion_must_register_again(self) -> None:
        store = CredentialStore.for_resource(self.server.url, "agent", Path(self.tmp.name))
        store.write({"kind": "agent", "resource": self.server.url, "token_endpoint": "x", "identity_endpoint": "y",
                     "registration": {"identity": {"assertion": fake_jwt(self.clock.now - 10)}}})
        with self.assertRaises(OppAuthError) as ctx:
            AgentCredentialAuth(self.server.url, store=store, clock=self.clock.time).token()
        self.assertEqual(ctx.exception.code, "expired_assertion")


class HardeningTests(Base):
    """The credential lock and refresh-token guard, device-poll resilience, https only, and the list_tools guard."""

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
        self.assertEqual(saved(self.device_auth().store)["refresh_token"], "refresh-3")

    def test_a_refused_refresh_token_rotated_by_another_writer_is_not_forgotten(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        self.state.refresh_counter = 1  # the server now expects refresh-1 ...
        store = auth.store

        def other_writer(form) -> None:  # ... which another sign-in just saved, without the lock
            if form["refresh_token"] == "refresh-0":
                store.write({**saved(store), "refresh_token": "refresh-1"})
        self.state.on_refresh = other_writer
        self.assertEqual(auth.token(force_refresh=True), "access-2")
        self.assertEqual(saved(store)["refresh_token"], "refresh-2")

    def _hold_lock_in_another_process(self, store_path: Path, seconds: float, marker: Path):
        import subprocess
        code = (f"import sys, time; sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
                "from opp_client.auth import CredentialStore\n"
                f"with CredentialStore({str(store_path)!r}).locked():\n"
                "    print('ready', flush=True)\n"
                f"    time.sleep({seconds})\n"
                f"    open({str(marker)!r}, 'w').write('done')\n")
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        assert child.stdout is not None
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        return child

    def test_a_lock_held_by_another_process_makes_us_wait(self) -> None:
        store_path = Path(self.tmp.name) / "credentials" / "x" / "default.json"
        marker = Path(self.tmp.name) / "holder-done"
        child = self._hold_lock_in_another_process(store_path, 0.6, marker)
        with CredentialStore(store_path).locked():
            self.assertTrue(marker.exists())  # we got in only after the holder finished
        child.wait(10)

    def test_a_killed_holder_releases_the_lock(self) -> None:
        store_path = Path(self.tmp.name) / "credentials" / "x" / "default.json"
        child = self._hold_lock_in_another_process(store_path, 60, Path(self.tmp.name) / "never")
        child.kill()
        child.wait(10)
        started = time.monotonic()
        with CredentialStore(store_path).locked():
            pass
        self.assertLess(time.monotonic() - started, 2)

    def test_a_valid_token_is_read_without_waiting_for_a_slow_refresher(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        child = self._hold_lock_in_another_process(auth.store.path, 2, Path(self.tmp.name) / "done")
        started = time.monotonic()
        self.assertEqual(auth.token(), "access-0")
        self.assertLess(time.monotonic() - started, 0.5)
        child.kill()
        child.wait(10)

    def _refresh_in_background(self):
        import threading
        self.state.refresh_delay = 0.5
        refresher = DeviceCodeAuth(self.server.url, config_dir=Path(self.tmp.name))
        errors: list = []

        def run() -> None:
            try:
                refresher.token(force_refresh=True)
            except OppAuthError as exc:
                errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 10
        while not self.state.token_requests or self.state.token_requests[-1]["grant_type"] != "refresh_token":
            self.assertLess(time.monotonic(), deadline, "the background refresh never started")
            time.sleep(0.01)  # wait until the refresh is in flight, holding the lock
        return thread, errors

    def test_logout_during_a_refresh_stays_logged_out(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"}]
        auth = self.device_auth()
        auth.login()
        thread, _ = self._refresh_in_background()
        auth.logout()
        thread.join()
        self.assertIsNone(auth.store.read())
        self.assertFalse(auth.has_credential())

    def test_login_during_a_refresh_is_not_overwritten(self) -> None:
        self.state.device_script = [{"access_token": "access-0", "refresh_token": "refresh-0"},
                                    {"access_token": "fresh-login", "refresh_token": "fresh-refresh"}]
        auth = self.device_auth()
        auth.login()
        thread, _ = self._refresh_in_background()
        auth.login()
        thread.join()
        self.assertEqual(saved(auth.store)["refresh_token"], "fresh-refresh")

    def test_saved_credentials_refuse_windows(self) -> None:
        from unittest import mock
        with mock.patch.object(sys, "platform", "win32"):
            with self.assertRaises(OppAuthError) as ctx:
                CredentialStore(Path(self.tmp.name) / "x.json")
        self.assertEqual(ctx.exception.code, "unsupported_platform")

    def test_python_credentials_never_use_the_node_file(self) -> None:
        path = CredentialStore.for_resource(self.server.url, "default", Path(self.tmp.name)).path
        self.assertEqual(path.name, "default.json")

    def test_requires_https_except_for_localhost(self) -> None:
        from opp_client.auth import discover
        with self.assertRaises(OppAuthError) as ctx:
            Transport("http://plain.example/mcp")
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
        auth = AgentCredentialAuth(self.server.url, agent_name="example-app", config_dir=Path(self.tmp.name),
                                   clock=self.clock.time)
        self.assertFalse(auth.has_credential())
        err = io.StringIO()
        with redirect_stderr(err):
            status = auth.login(login_hint="person@example.com", read_code=lambda prompt: next(codes),
                                on_prompt=prompts.append)
        self.assertEqual((status["registered"], status["claimed"]), (True, True))
        claim_start = next(r for r in self.state.identity_requests if r.get("type") == "service_auth")
        self.assertEqual(claim_start["login_hint"], "person@example.com")
        self.assertTrue(auth.has_credential())
        self.assertEqual(prompts, [f"{self.server.base}/claim/abc"])
        self.assertIn("agent-example-app", auth.store.path.name)
        for secret in ("claim-secret", "agent-refresh"):
            self.assertNotIn(secret, err.getvalue())
        self.assertEqual(auth.login()["claimed"], True)  # idempotent: no new registration or claim
        self.assertEqual(sum(1 for r in self.state.identity_requests if r.get("type") == "anonymous"), 1)
        self.state.tools["t"] = lambda args, i: FakeOpp.ok({"ok": True})
        self.assertEqual(self.transport(auth).call_tool("t", {}), {"ok": True})

    def test_agent_claim_without_a_login_hint_is_refused_before_anything_is_registered(self) -> None:
        auth = AgentCredentialAuth(self.server.url, agent_name="example-app", config_dir=Path(self.tmp.name),
                                   clock=self.clock.time)
        for hint in (None, "", "  "):
            with self.subTest(hint=hint), self.assertRaises(OppAuthError) as ctx:
                auth.login(login_hint=hint, read_code=lambda prompt: "RIGHT-CODE", on_prompt=lambda uri: None)
            self.assertEqual(ctx.exception.code, "login_hint_required")
        self.assertEqual(self.state.identity_requests, [])
        self.assertFalse(auth.has_credential())
        auth.register()
        with self.assertRaises(OppAuthError) as ctx:
            auth.start_claim(login_hint=None)
        self.assertEqual(ctx.exception.code, "login_hint_required")
        self.assertEqual([r.get("type") for r in self.state.identity_requests], ["anonymous"], "no claim was started")

    def test_agent_claims_turned_off_at_the_provider_say_who_can_fix_it(self) -> None:
        self.state.claims_disabled = True
        auth = AgentCredentialAuth(self.server.url, agent_name="example-app", config_dir=Path(self.tmp.name),
                                   clock=self.clock.time)
        with self.assertRaises(OppAuthError) as ctx:
            auth.login(login_hint="person@example.com", read_code=lambda prompt: "RIGHT-CODE",
                       on_prompt=lambda uri: None)
        self.assertEqual(ctx.exception.code, "auth_method_disabled")
        self.assertEqual(ctx.exception.message, "Claim start: The O++ server's sign-in provider has this sign-in "
                                                "method turned off for this environment; ask its admin.")
        self.assertFalse(ctx.exception.retryable)

    def test_revoke_registration_revokes_a_record_and_leaves_its_file(self) -> None:
        auth = AgentCredentialAuth(self.server.url, agent_name="example-app", config_dir=Path(self.tmp.name),
                                   clock=self.clock.time)
        with redirect_stderr(io.StringIO()):
            auth.login(login_hint="person@example.com", read_code=lambda prompt: "RIGHT-CODE",
                       on_prompt=lambda uri: None)
        saved = auth.store.read()
        assert saved is not None
        AgentCredentialAuth.revoke_registration(saved)
        self.assertEqual(self.state.revoke_requests, [{"token": "agent-refresh-0", "token_type_hint": "refresh_token"}])
        self.assertEqual(auth.store.read(), saved, "no file is changed")
        registration = saved["registration"]
        unclaimed = {**saved, "registration": {**registration, "identity": {"assertion": "an-assertion"}}}
        AgentCredentialAuth.revoke_registration(unclaimed)  # no refresh token: the assertion, named as such
        self.assertEqual(self.state.revoke_requests[-1], {"token": "an-assertion",
                                                          "token_type_hint": "identity_assertion"})
        for record in ({**saved, "revocation_endpoint": None}, {**saved, "revocation_endpoint": "nonsense"},
                       {**saved, "revocation_endpoint": "http://auth.example.test/revoke"},
                       {**unclaimed, "revocation_endpoint": "http://auth.example.test/revoke"},
                       {**saved, "revocation_endpoint": "https://[bad/revoke"},
                       {**saved, "revocation_endpoint": "https://user:pw@auth.example.test/revoke"},
                       {**saved, "revocation_endpoint": "https:///revoke"},
                       {**saved, "revocation_endpoint": "https://auth.example.test:port/revoke"},
                       {**saved, "revocation_endpoint": "https://\u0130.example/revoke"}, ["not", "a", "record"],
                       {**saved, "registration": {**registration, "identity": "not a mapping"}},
                       {**saved, "registration": {**registration, "identity": {"refresh_token": "flat"}}}):
            with self.subTest(record=record), self.assertRaises(OppAuthError) as ctx:
                AgentCredentialAuth.revoke_registration(record)
            self.assertEqual(ctx.exception.code, "not_revocable")
        self.assertEqual(len(self.state.revoke_requests), 2, "nothing sent for a record that can't be revoked")



class RevocationAnswerTests(unittest.TestCase):
    """Reading any answer raises only OppError: what a broken provider sends is a coded error, never a traceback."""

    RECORD = {"revocation_endpoint": "https://auth.example.test/revoke",
              "registration": {"id": "agent_reg_1", "identity": {"refresh_token": {"value": "refresh-1"}}}}

    def revoke_answered(self, status: int, body: bytes) -> OppError:
        from opp_client import _http
        from unittest import mock
        with mock.patch("opp_client.auth._http.post_form", lambda url, form, **_: _http.HttpResponse(status, {}, body)):
            with self.assertRaises(OppError) as ctx:
                AgentCredentialAuth.revoke_registration(self.RECORD)
        return ctx.exception

    def test_an_unreadable_error_body_is_the_status_alone(self) -> None:
        for name, body in (("a number over 4300 digits", b'{"error": ' + b"1" * 5000 + b"}"),
                           ("JSON nested 100k deep", b"[" * 100_000 + b"]" * 100_000)):
            with self.subTest(body=name):
                error = self.revoke_answered(400, body)
                self.assertEqual((error.code, error.retryable), ("http_400", False))

    def test_a_retry_after_it_cant_read_is_ignored(self) -> None:
        for retry_after in ({"seconds": 5}, [5], 10 ** 400, "soon"):
            with self.subTest(retry_after=retry_after):
                import json
                error = self.revoke_answered(429, json.dumps({"error": "rate_limited", "retry_after": retry_after})
                                             .encode())
                self.assertEqual((error.code, error.retryable, error.retry_after), ("rate_limited", True, None))

    def test_a_redirect_is_returned_as_its_status_and_its_location_is_never_read(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(int(self.path.rsplit("/", 1)[-1]))
                self.send_header("Location", "http://[unparseable")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - urllib's name
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for code in (301, 302, 303, 307, 308):  # every status urllib's redirect handler would follow
            with self.subTest(code=code):
                record = {**self.RECORD, "revocation_endpoint": f"http://127.0.0.1:{server.server_port}/{code}"}
                with self.assertRaises(OppError) as ctx:
                    AgentCredentialAuth.revoke_registration(record)
                self.assertEqual(ctx.exception.code, f"http_{code}", "the POST was sent: not not_revocable")

    def test_a_wait_a_server_sends_is_kept_only_when_time_sleep_can_use_it(self) -> None:
        """One rule (usable_wait, applied by OppError) for every reader: the sign-in answer, a Retry-After header
        and a tool error's retry_after_seconds."""
        import json
        from opp_client import _http
        from opp_client.auth import _auth_response
        from opp_client.errors import MAX_WAIT_SECONDS, tool_error_from_payload
        cases = [(7, 7.0), ("7", 7.0), (-1, None), (0, None), (True, None), (float("nan"), None), ("nan", None),
                 ("inf", MAX_WAIT_SECONDS), (float("inf"), MAX_WAIT_SECONDS), (9.3e9, MAX_WAIT_SECONDS)]
        for sent, kept in cases:
            with self.subTest(sent=sent):
                tool = tool_error_from_payload({"error": {"code": "rate_limited", "retryable": True,
                                                          "retry_after_seconds": sent}})
                header = {"retry-after": str(sent)} if not isinstance(sent, bool) else {"retry-after": "true"}
                answers = [_http.HttpResponse(429, {}, json.dumps({"error": "rate_limited", "retry_after": sent})
                                              .encode()), _http.HttpResponse(429, header, b"")]
                waits = [tool.retry_after]
                for resp in answers:
                    with self.assertRaises(OppError) as ctx:
                        _auth_response(resp, "Agent token exchange")
                    waits.append(ctx.exception.retry_after)
                self.assertEqual(waits, [kept] * 3)


if __name__ == "__main__":
    unittest.main()
