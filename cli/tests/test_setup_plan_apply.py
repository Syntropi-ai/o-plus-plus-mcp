"""opp plan / apply / approve against an in-memory O++ with the live server's tool contract."""

from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from opp_cli.apply import EXIT_APPROVALS_PENDING, EXIT_ERROR, EXIT_OK, apply
from opp_cli.approve import approve
from opp_cli.plan import build_plan, idempotency_key, render
from opp_cli.setup_file import SetupError, load, parse
from opp_client import OppAuthError, OppToolError

from .fake_server import FakeServer, FakeSessions

REPO = Path(__file__).resolve().parents[2]
STARTER = REPO / "examples" / "starter.yaml"
FULL_SETUP = Path(__file__).resolve().parent / "fixtures" / "full-setup.yaml"  # two agents, a grant, pii_free
VARIABLES = {"MEMBER_EMAIL": "member@example.com", "HELPER_AGENT_REGISTRATION_ID": "agent_reg_helperagent"}
SERVER = "https://agent.syntropi.ai/mcp"  # text only: a fake stands in for every server
OTHER_SERVER = "https://other.example/mcp"
AGENTS = ("example-app", "helper-agent")


def full_setup():
    return load(FULL_SETUP, VARIABLES)


def run_apply(server: FakeServer, setup=None) -> tuple[int, str]:
    sessions = FakeSessions(server)
    out = io.StringIO()
    code = apply(build_plan(setup or full_setup(), sessions), sessions, "full-setup.yaml", out)
    return code, out.getvalue()


def run_approve(server: FakeServer, setup=None, answer=lambda prompt: "approve") -> tuple[int, str]:
    """The owner runs opp approve on the setup file in their own terminal; it must never act as an agent."""
    out = io.StringIO()
    before = len(server.calls)
    code = approve(setup or full_setup(), FakeSessions(server), SERVER, ask=answer, out=out, interactive=True)
    assert {actor for actor, _, _ in server.calls[before:]} <= {"owner"}, "approve opened an agent credential"
    return code, out.getvalue()


class SchemaTests(unittest.TestCase):
    def test_example_matches_the_schema(self):
        setup = full_setup()
        self.assertEqual(setup.data["environment"], "production")
        self.assertTrue(setup.spaces["work"]["pii_free"])

    def test_missing_variable_is_an_error_not_an_empty_string(self):
        with self.assertRaisesRegex(SetupError, "MEMBER_EMAIL"):
            load(FULL_SETUP, {})

    def test_unknown_fields_and_bad_credits_are_refused(self):
        with self.assertRaisesRegex(SetupError, "schema"):
            parse("version: 1\nspaces: {a: {title: A, owner_id: x}}\n", {})
        with self.assertRaisesRegex(SetupError, "schema"):
            parse("version: 1\nagents: {a: {grant: {per_task_max_credits: '1e9', monthly_commitment_max_credits: '1'}}}\n", {})

    def test_references_to_undeclared_spaces_are_refused(self):
        with self.assertRaisesRegex(SetupError, "unknown space"):
            parse("version: 1\nagents: {a: {follows: [{space: nope}]}}\n", {})

    def test_enabled_continuation_needs_its_caps(self):
        with self.assertRaisesRegex(SetupError, "schema"):
            parse("version: 1\nspaces: {s: {title: S}}\nhosted_agents: {c: {agent: curator, request: r, "
                  "read_spaces: [s], continuation: {enabled: true}}}\n", {})


class PlanTests(unittest.TestCase):
    def test_plan_from_nothing(self):
        server = FakeServer(signed_in_agents=AGENTS)
        plan = build_plan(full_setup(), FakeSessions(server))
        self.assertEqual(server.writes(), [], "plan is read-only")
        ops = [(a.op, a.key) for a in plan.ordered()]
        self.assertEqual(ops[:3], [("create", "space:work"), ("create", "channel:work:tasks"),
                                   ("ensure", "member:work:m***@example.com")])
        self.assertIn(("follow", "follow:example-app:work/tasks"), ops)
        self.assertIn(("approve", "grant:helper-agent"), ops)
        self.assertIn("1 for the owner to approve", render(plan))

    def test_plan_on_a_partial_fixture_shows_only_the_gaps(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        plan = build_plan(full_setup(), FakeSessions(server))
        changes = [(a.op, a.key) for a in plan.changes]
        self.assertEqual(changes, [
            ("create", "channel:work:tasks"),
            ("follow", "follow:example-app:work/tasks"),  # example-app follows the Space, not yet the channel
            ("follow", "follow:helper-agent:work/tasks"),
            ("approve", "grant:helper-agent"),             # live grant is 100 / 1000, the file says 100 / 2000
        ])
        grant = next(a for a in plan.actions if a.key == "grant:helper-agent")
        self.assertIn("monthly commitment ceiling: '1000' -> '2000'", "\n".join(grant.lines))

    def test_personal_space_is_never_matched_and_emails_are_masked(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        text = render(build_plan(full_setup(), FakeSessions(server)))
        self.assertNotIn("member@example.com", text)
        self.assertIn("m***@example.com", text)

    def test_an_unsigned_agents_follows_are_left_for_it_not_guessed(self):
        server = FakeServer(signed_in_agents=("example-app",))
        plan = build_plan(full_setup(), FakeSessions(server))
        self.assertEqual(plan.blocked, [])
        left = [a for a in plan.actions if a.key == "agent:helper-agent"]
        self.assertEqual([a.op for a in left], ["info"])
        self.assertIn("follows left for the agent", left[0].summary)
        self.assertIn("opp apply --as-agent helper-agent", left[0].summary)
        self.assertFalse(any(a.actor == "helper-agent" for a in plan.actions))

    def test_pii_free_mismatch_is_a_conflict_and_apply_writes_nothing(self):
        server = FakeServer.from_fixture("wrong-pii.json", signed_in_agents=AGENTS)
        code, out = run_apply(server)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("pii_free", out)
        self.assertEqual(server.writes(), [])


class ApplyTests(unittest.TestCase):
    def test_apply_from_nothing_runs_in_dependency_order(self):
        server = FakeServer(signed_in_agents=AGENTS)
        code, _ = run_apply(server)
        self.assertEqual(code, EXIT_APPROVALS_PENDING)
        order = [tool for _, tool, _ in server.writes()]
        self.assertEqual(order, ["space_create", "space_request_channel", "space_add_member",
                                 "space_set_follow", "space_set_follow"])
        space_id = server.spaces[0]["space_id"]
        channel_id = server.channels[space_id][0]["channel_id"]
        _, _, channel_args = server.writes()[1]
        self.assertEqual(channel_args["space_id"], space_id, "the channel uses the Space created in this run")
        follows = [(actor, args["target"]) for actor, tool, args in server.writes() if tool == "space_set_follow"]
        self.assertEqual(follows, [("example-app", {"level": "channel", "channel_id": channel_id}),
                                   ("helper-agent", {"level": "channel", "channel_id": channel_id})])
        self.assertTrue(server.spaces[0]["pii_free"])

    def test_second_apply_writes_nothing(self):
        server = FakeServer(signed_in_agents=AGENTS)
        run_apply(server)
        server.calls.clear()
        code, out = run_apply(server)
        self.assertEqual(code, EXIT_APPROVALS_PENDING, "the grant still waits for the owner")
        writes = [(tool, args) for _, tool, args in server.writes()]
        # Membership can't be read by email, so apply re-sends it and the server confirms nothing changed.
        self.assertEqual([tool for tool, _ in writes], ["space_add_member"])
        self.assertIn("No changes.", out)

    def test_after_the_owner_approves_a_rerun_is_a_no_op(self):
        server = FakeServer(signed_in_agents=AGENTS)
        run_apply(server)
        run_approve(server)
        server.calls.clear()
        code, out = run_apply(server)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("No changes.", out)
        self.assertEqual({tool for _, tool, _ in server.writes()}, {"space_add_member"})

    def test_idempotency_keys_are_stable_per_setup_and_resource(self):
        setup = full_setup()
        self.assertEqual(idempotency_key(setup, "space:work"), idempotency_key(full_setup(), "space:work"))
        self.assertNotEqual(idempotency_key(setup, "space:work"), idempotency_key(setup, "channel:work:tasks"))
        self.assertTrue(8 <= len(idempotency_key(setup, "space:work")) <= 200)

    def test_a_retried_apply_replays_the_same_create(self):
        server = FakeServer(signed_in_agents=AGENTS)
        setup = full_setup()
        plan = build_plan(setup, FakeSessions(server))
        create = next(a for a in plan.actions if a.key == "space:work")
        assert create.build is not None
        first = create.build(plan.ids)
        server.call("owner", "space_create", first)   # the first attempt landed but its answer was lost
        server.spaces.clear()                           # ...and isn't listed yet
        plan = build_plan(setup, FakeSessions(server))
        build = next(a for a in plan.actions if a.key == "space:work").build
        assert build is not None
        again = build(plan.ids)
        self.assertEqual(first["idempotency_key"], again["idempotency_key"])


REVOKE = ('grant:\n      per_task_max_credits: "100"\n      monthly_commitment_max_credits: "2000"', "grant: null")


def full_setup_with(*replacements: tuple[str, str]):
    text = FULL_SETUP.read_text()
    for old, new in replacements:
        assert old in text, old
        text = text.replace(old, new)
    return parse(text, VARIABLES)


class OwnerApprovalTests(unittest.TestCase):
    def test_apply_sends_none_of_the_plans_owner_approvals(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        plan = build_plan(full_setup(), FakeSessions(server))
        owner_only = {(a.tool, json.dumps(a.build(plan.ids), sort_keys=True)) for a in plan.approvals
                      if a.tool and a.build}
        self.assertTrue(owner_only)
        code, out = run_apply(server)
        self.assertEqual(code, EXIT_APPROVALS_PENDING)
        sent = {(tool, json.dumps(args, sort_keys=True)) for _, tool, args in server.calls}
        self.assertFalse(owner_only & sent)
        self.assertEqual(server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"], "1000")
        self.assertIn("opp approve full-setup.yaml", out)

    def test_approve_refuses_without_an_interactive_terminal(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        out = io.StringIO()
        code = approve(full_setup(), FakeSessions(server), SERVER, ask=lambda _: "approve", out=out, interactive=False)
        self.assertEqual((code, server.calls), (EXIT_ERROR, []))

    def test_approve_names_the_server_and_the_signed_in_owner_first(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        _, shown = run_approve(server, answer=lambda _: "skip")
        first = shown.splitlines()[:4]
        self.assertEqual(first, [f"O++ server:  {SERVER}",  # --var names in name order
                                 "From --var:  HELPER_AGENT_REGISTRATION_ID -> agents.helper-agent.registration_id",
                                 "From --var:  MEMBER_EMAIL -> spaces.work.members[0].email",
                                 "Signed in as 'Account Owner' <owner@example.com>"])

    def test_the_readme_approve_command_parses(self):
        import shlex
        from opp_cli.main import parser
        line = next(l for l in (REPO / "cli" / "README.md").read_text().splitlines() if l.startswith("opp approve --server"))
        args = parser().parse_args(shlex.split(line)[1:])
        self.assertEqual((args.command, args.server, args.file), ("approve", SERVER, "examples/starter.yaml"))
        self.assertEqual(parser().parse_args(["--server", SERVER, "plan", "f.yaml"]).server, SERVER)

    def test_approve_never_takes_the_server_from_the_setup_file(self):
        from opp_cli import main as cli
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"OPP_SERVER": ""}):
            path = Path(directory) / "setup.yaml"
            path.write_text("version: 1\nserver: https://agent.syntropi.ai/mcp\n")
            err = io.StringIO()
            with mock.patch.object(cli, "LiveSessions") as sessions, mock.patch("sys.stderr", err):
                self.assertEqual(cli.main(["approve", str(path)]), EXIT_ERROR)
            sessions.assert_not_called()
            self.assertIn("--server or OPP_SERVER", err.getvalue())

    def test_owner_can_skip_or_approve_each_change(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        run_approve(server, answer=lambda _: "yes")
        self.assertEqual(server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"], "1000", "only 'approve' approves")
        self.assertEqual(run_approve(server)[0], EXIT_OK)
        self.assertEqual(server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"], "2000")
        code, shown = run_approve(server)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("Nothing for the owner to approve", shown)

    def test_the_prompt_shows_the_agent_its_registration_and_every_term_live_and_new(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        server.grants["agent_reg_helperagent"]["committed_credits"] = "12.5"
        _, shown = run_approve(server, answer=lambda _: "skip")
        for text in ("SET the spending grant of linked agent 'helper-agent', registration agent_reg_helperagent "
                     "(named in the setup file)",
                     "per-Task maximum:           '100' -> '100'",
                     "monthly commitment ceiling: '1000' -> '2000'",
                     "committed this month:       '12.5'"):
            self.assertIn(text, shown)

    def test_the_grant_goes_to_the_named_registration_without_any_agent_sign_in(self):
        """The owner's terminal has no agent credentials (another OS user or device): nothing changes."""
        server = FakeServer.from_fixture("partial.json")  # no agent is signed in here
        code, shown = run_approve(server)
        self.assertEqual(code, EXIT_OK, shown)
        self.assertNotIn("opp agent login", shown)
        self.assertEqual(server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"], "2000")

    def test_an_agent_signed_in_as_another_registration_is_a_conflict_for_plan_and_apply(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        setup = parse(FULL_SETUP.read_text(), {**VARIABLES, "HELPER_AGENT_REGISTRATION_ID": "agent_reg_someoneelse"})
        plan = build_plan(setup, FakeSessions(server))
        self.assertIn("agent 'helper-agent' here is signed in as agent_reg_helperagent", render(plan))
        self.assertEqual(run_apply(server, setup=setup)[0], EXIT_ERROR)
        self.assertEqual(server.writes(), [])

    def test_a_grant_needs_a_registration_in_the_file(self):
        with self.assertRaisesRegex(SetupError, "registration_id"):
            parse(FULL_SETUP.read_text().replace('    registration_id: "${HELPER_AGENT_REGISTRATION_ID}"\n', ""), VARIABLES)

    def test_a_cap_cut_is_computed_live_and_sent_as_shown(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        cut = full_setup_with(('per_task_max_credits: "100"', 'per_task_max_credits: "10"'),
                              ('monthly_commitment_max_credits: "2000"', 'monthly_commitment_max_credits: "500"'))
        self.assertEqual(run_apply(server, setup=cut)[0], EXIT_APPROVALS_PENDING)
        code, shown = run_approve(server, setup=cut)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("monthly commitment ceiling: '1000' -> '500'", shown)
        grant = server.grants["agent_reg_helperagent"]
        self.assertEqual((grant["per_task_max_credits"], grant["monthly_commitment_max_credits"]), ("10", "500"))

    def test_a_revoke_needs_no_agent_and_a_revoked_grant_reads_as_revoked(self):
        server = FakeServer.from_fixture("partial.json")
        server.grants["agent_reg_helperagent"]["committed_credits"] = "7"
        revoke = full_setup_with(REVOKE)
        code, shown = run_approve(server, setup=revoke)
        self.assertEqual(code, EXIT_OK, shown)
        self.assertIn("REVOKE the spending grant of linked agent 'helper-agent', registration agent_reg_helperagent", shown)
        self.assertIn("per-Task maximum:           '100' -> revoked", shown)
        self.assertFalse(server.grants["agent_reg_helperagent"]["active"])
        _, shown = run_approve(server, answer=lambda _: "skip")  # the file grants again; the live grant is revoked
        self.assertIn("per-Task maximum:           revoked -> '100'", shown)
        self.assertIn("committed this month:       '7'", shown)

    def test_a_grant_that_moves_after_it_was_shown_is_not_sent(self):
        server = FakeServer.from_fixture("partial.json")

        def moved(_):
            server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"] = "5000"
            return "approve"

        code, shown = run_approve(server, answer=moved)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("the live grant changed after it was shown; run opp approve again", shown)
        self.assertFalse(any(tool == "agent_grant_set" for _, tool, _ in server.calls))

    def test_an_expired_agent_sign_in_leaves_its_follows_to_it_and_the_owners_grant_still_works(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        server.expired_sign_ins.add("helper-agent")
        plan = build_plan(full_setup(), FakeSessions(server))
        self.assertIn("follows left for the agent: 'helper-agent'", render(plan))
        server.expired_sign_ins.clear()
        self.assertEqual(run_approve(server)[0], EXIT_OK)

    def test_an_auth_error_prints_one_line_instead_of_a_traceback(self):
        from opp_cli import main as cli
        for code, message in (("unsupported_platform", "not supported on Windows yet"),
                              ("not_signed_in", "The sign-in expired or was revoked; sign in again."),
                              ("credentials_not_saved", "The new sign-in could not be saved.")):
            err = io.StringIO()
            with mock.patch.object(cli._client, "login_owner", side_effect=OppAuthError(code, message)), \
                    mock.patch("sys.stderr", err):
                exit_code = cli.main(["--server", SERVER, "login"])
            self.assertEqual((exit_code, err.getvalue()), (EXIT_ERROR, f"opp: {code}: {message}\n"))


HOSTED = """
version: 1
environment: qa
spaces:
  work: {title: Work, pii_free: true}
hosted_agents:
  task-curator:
    agent: research
    request: Curate finished tasks into knowledge.
    read_spaces: [work]
    write_spaces: [work]
    retention: findings
    continuation:
      enabled: true
      per_task_max_credits: "20"
      total_commitment_max_credits: "200"
      accepted_rate_card: rc_test
      expires_at: "2026-12-31T00:00:00.000Z"
"""


def hosted(text=HOSTED, **replacements):
    for old, new in replacements.items():
        text = text.replace(old, new)
    return parse(text, {})


class HostedAgentTests(unittest.TestCase):
    def enabled(self, setup=None):
        """A hosted continuation the owner enabled, that has since committed 35 Credits."""
        server = FakeServer()
        run_apply(server, setup=setup or hosted())
        run_approve(server, setup=setup or hosted())
        self.assertTrue(server.setups[0]["subscription"]["enabled"])
        server.setups[0]["subscription"]["committed_credits"] = "35"
        server.calls.clear()
        return server

    def configure_actions(self, server):
        return [args["action"] for _, tool, args in server.calls if tool == "agent_configure"]

    def test_hosted_setup_is_configured_and_its_caps_go_to_the_owner(self):
        server = FakeServer()
        code, _ = run_apply(server, setup=hosted())
        self.assertEqual(code, EXIT_APPROVALS_PENDING)
        self.assertEqual(self.configure_actions(server), ["create"])
        self.assertEqual(server.calls[-1][2]["configuration"]["read_space_ids"], [server.spaces[0]["space_id"]])
        self.assertFalse(server.setups[0].get("subscription", {}).get("enabled"))
        code, _ = run_approve(server, setup=hosted())
        self.assertEqual(code, 0)
        self.assertTrue(server.setups[0]["subscription"]["enabled"])
        server.calls.clear()
        code, out = run_apply(server, setup=hosted())
        self.assertEqual((code, server.writes()), (EXIT_OK, []))

    def test_an_enable_waits_until_apply_has_sent_the_configuration(self):
        server = FakeServer()
        code, shown = run_approve(server, setup=hosted())
        self.assertEqual(code, 1)
        self.assertIn("run opp apply, then opp approve", shown)
        self.assertEqual(server.writes(), [])

    def test_the_full_live_configuration_and_prices_are_shown(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        _, shown = run_approve(server, setup=hosted(), answer=lambda _: "skip")
        for text in ("ENABLE hosted continuation of 'task-curator'", "live continuation now: never enabled", "live revision 1",
                     "per-Task maximum:           off -> '20'", "total commitment ceiling:   off -> '200'",
                     "accepted rate card:         off -> 'rc_test'", "'2026-12-31T00:00:00.000Z'",
                     "quiet review interval (s):  off -> off", '"timeout_seconds": 900',
                     "live prices on rate card 'rc_test':", "compute, Credits per minute:            '0.5'",
                     "'output': '1500'", "markup:                                 20 %",
                     "compute price includes the markup:      True"):
            self.assertIn(text, shown)

    def test_a_configuration_change_after_the_prompt_is_refused_by_its_revision(self):
        server = FakeServer()
        run_apply(server, setup=hosted())

        def change_underneath(_):
            server.setups[0]["revision"] += 1
            server.setups[0]["configuration"]["request"] = "Something else entirely."
            return "approve"

        code, shown = run_approve(server, setup=hosted(), answer=change_underneath)
        self.assertEqual(code, 1)
        self.assertIn("agent_setup_changed", shown)
        self.assertFalse(server.setups[0].get("subscription", {}).get("enabled"))

    def test_a_rate_card_that_is_not_live_is_not_resolved_and_cannot_forge_a_line(self):
        forged = "rc_test\\n  per-Task maximum:           1 Credits"
        server = FakeServer()
        run_apply(server, setup=hosted(rc_test=f'"{forged}"'))
        code, shown = run_approve(server, setup=hosted(rc_test=f'"{forged}"'))
        self.assertEqual(code, 1)
        self.assertIn("rate card 'rc_test\\n  per-Task maximum:           1 Credits' is not the live rate card 'rc_test'", shown)
        self.assertNotIn("\n  per-Task maximum:           1 Credits", shown)
        server.pricing["rate_card_id"] = "rc_next"
        code, shown = run_approve(server, setup=hosted())
        self.assertEqual(code, 1)
        self.assertIn("rate card 'rc_test' is not the live rate card 'rc_next'", shown)
        self.assertNotIn("enable", self.configure_actions(server))

    def test_lower_caps_or_an_earlier_expiry_on_an_enabled_continuation_go_to_the_owner(self):
        server = self.enabled()
        lowered = hosted(**{'per_task_max_credits: "20"': 'per_task_max_credits: "5"', '"200"': '"50"',
                            "2026-12-31": "2026-12-20"})
        self.assertIn("change hosted continuation for 'task-curator' at 5", render(build_plan(lowered, FakeSessions(server))))
        code, _ = run_apply(server, setup=lowered)
        self.assertEqual((code, server.writes()), (EXIT_APPROVALS_PENDING, []))
        code, shown = run_approve(server, setup=lowered)
        self.assertEqual(code, 0)
        for text in ("CHANGE hosted continuation", "enabled, '35' Credits committed",
                     "note: this restarts the continuation's schedule: O++ checks at once and re-anchors quiet review",
                     "per-Task maximum:           '20' -> '5'", "total commitment ceiling:   '200' -> '50'",
                     "expires at:                 '2026-12-31T00:00:00.000Z' -> '2026-12-20T00:00:00.000Z'"):
            self.assertIn(text, shown)
        live = server.setups[0]["subscription"]
        self.assertEqual((live["per_task_max_credits"], live["total_commitment_max_credits"], live["expires_at"]),
                         ("5", "50", "2026-12-20T00:00:00.000Z"))
        server.calls.clear()
        self.assertEqual((run_apply(server, setup=lowered)[0], server.writes()), (EXIT_OK, []))

    def test_an_unchanged_enabled_continuation_is_not_sent_again(self):
        server = self.enabled()
        self.assertEqual(build_plan(hosted(), FakeSessions(server)).changes, [])
        code, shown = run_approve(server, setup=hosted(**{'"20"': '"20.0"'}))  # the same amount, written differently
        self.assertEqual(code, 0)
        self.assertIn("Nothing for the owner to approve", shown)
        self.assertEqual(server.writes(), [])

    def test_removing_quiet_review_is_planned_and_sent(self):
        with_quiet = HOSTED + "      quiet_review_interval_seconds: 3600\n"
        server = self.enabled(hosted(with_quiet))
        self.assertEqual(server.setups[0]["subscription"]["quiet_review_interval_seconds"], 3600)
        plan = build_plan(hosted(), FakeSessions(server))
        self.assertEqual([a.key for a in plan.approvals], ["hosted:task-curator:continuation"])
        code, shown = run_approve(server, setup=hosted())
        self.assertEqual(code, 0)
        self.assertIn("quiet review interval (s):  3600 -> off", shown)
        enable = next(args for _, tool, args in server.calls if tool == "agent_configure")
        self.assertNotIn("quiet_review_interval_seconds", enable)
        self.assertNotIn("quiet_review_interval_seconds", server.setups[0]["subscription"])

    def test_a_running_task_fails_only_that_change_and_says_to_stop_it(self):
        server = self.enabled(hosted(HOSTED + AGENT_GRANT))
        server.signed_in.add("helper-agent")
        server.setups[0]["subscription"]["current_task_id"] = "task_running"
        server.tasks["task_running"] = "running"
        lowered = hosted(HOSTED + AGENT_GRANT.replace('"2000"', '"3000"'), **{'"200"': '"100"'})
        code, shown = run_approve(server, setup=lowered)
        self.assertEqual(code, 1)
        self.assertIn("current Task is still running; stop that Task first, then run opp approve again", shown)
        self.assertEqual(server.setups[0]["subscription"]["total_commitment_max_credits"], "200")
        self.assertEqual(server.grants["agent_reg_helperagent"]["monthly_commitment_max_credits"], "3000",
                         "the grant in the same run was still sent")

    def test_a_finished_task_does_not_block_a_change(self):
        server = self.enabled()
        server.setups[0]["subscription"]["current_task_id"] = "task_done"
        server.tasks["task_done"] = "succeeded"
        code, _ = run_approve(server, setup=hosted(**{'"200"': '"100"'}))
        self.assertEqual(code, 0)
        self.assertEqual(server.setups[0]["subscription"]["total_commitment_max_credits"], "100")

    def test_a_total_below_committed_is_not_resolved_and_suggests_disabling(self):
        server = self.enabled()  # 35 Credits committed
        below = hosted(**{'"200"': '"30"'})
        plan = build_plan(below, FakeSessions(server))
        self.assertEqual([a.op for a in plan.actions if a.key.startswith("hosted:task-curator:")], ["blocked"])
        self.assertIn("set continuation.enabled: false and run opp approve", render(plan))
        code, shown = run_approve(server, setup=below)
        self.assertEqual(code, 1)
        self.assertEqual(server.writes(), [])
        self.assertNotIn("already committed", render(build_plan(hosted(**{'"200"': '"40"'}), FakeSessions(server))))

    def test_disabling_stops_the_continuation(self):
        server = self.enabled()
        off = hosted(**{"enabled: true": "enabled: false"})
        code, shown = run_approve(server, setup=off)
        self.assertEqual(code, 0)
        self.assertIn("DISABLE hosted continuation of 'task-curator'", shown)
        self.assertIn("note: disabling also cancels the continuation's running Task, if there is one", shown)
        self.assertFalse(server.setups[0].get("subscription", {}).get("enabled"))

    def test_changing_the_request_updates_then_needs_a_new_approval(self):
        server = self.enabled()
        changed = hosted(**{"Curate finished": "Curate delivered"})
        warning = "O++ turns its enabled continuation off and cancels its running Task, if any, until the owner approves it again"
        self.assertIn(warning, render(build_plan(changed, FakeSessions(server))))
        code, out = run_apply(server, setup=changed)
        self.assertEqual(code, EXIT_APPROVALS_PENDING)
        self.assertIn(f"done: update hosted setup 'task-curator' configuration ({warning})", out)
        self.assertEqual(self.configure_actions(server), ["update"])
        self.assertFalse(server.setups[0]["subscription"]["enabled"])
        code, shown = run_approve(server, setup=changed)
        self.assertEqual(code, 0)
        self.assertIn("note: this restarts the continuation's schedule", shown)
        self.assertTrue(server.setups[0]["subscription"]["enabled"])


AGENT_GRANT = """agents:
  helper-agent:
    registration_id: agent_reg_helperagent
    grant:
      per_task_max_credits: "100"
      monthly_commitment_max_credits: "2000"
"""



def run_main(fake: FakeServer, argv: list[str], text: str, environ: dict[str, str] | None = None,
             sessions=None) -> tuple[int, str, str]:
    """The real opp entry point on a setup file, with the fake standing in for whichever server it chose."""
    from opp_cli import main as cli
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "setup.yaml"
        path.write_text(text)
        with mock.patch.dict(os.environ, {"OPP_SERVER": "", **(environ or {})}), \
                mock.patch.object(cli, "LiveSessions", lambda server: (sessions or FakeSessions)(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main([part if part != "FILE" else str(path) for part in argv])
    return code, out.getvalue(), err.getvalue()


def assert_refused(test: unittest.TestCase, pattern: str, *args, **kwargs) -> str:
    """opp refused on stderr, matching pattern, with exit 1 and nothing on stdout."""
    code, out, err = run_main(*args, **kwargs)
    test.assertEqual((code, out), (EXIT_ERROR, ""))
    test.assertRegex(err, pattern)
    return err


NOTES = 'version: 1\nspaces:\n  notes: {title: Notes, purpose: "notes ${GITHUB_TOKEN:-none}"}\n'


class SetupFileBoundaryTests(unittest.TestCase):
    """An agent may write the setup file; the owner runs it under their own sign-in."""

    def test_the_owners_environment_never_reaches_the_server(self):
        fake = FakeServer()
        code, out, _ = run_main(fake, ["apply", "--server", SERVER, "FILE"], NOTES, {"GITHUB_TOKEN": "ghp_owners_secret"})
        self.assertEqual(code, EXIT_OK)
        self.assertNotIn("ghp_owners_secret", json.dumps(fake.calls))
        self.assertEqual(fake.spaces[-1]["purpose"], "notes none")
        self.assertIn("From --var:  none", out)
        self.assertIn("done: create Space 'Notes'", out)
        assert_refused(self, "pass --var GITHUB_TOKEN=.*never reads it from the environment", FakeServer(), ["plan", "--server", SERVER, "FILE"], NOTES.replace(":-none", ""),
                     {"GITHUB_TOKEN": "ghp_owners_secret"})

    def test_plan_apply_and_approve_list_every_name_filled_from_var(self):
        named = ["--var", "GITHUB_TOKEN=public-note", "--var", "UNUSED=x"]
        for command in ("plan", "apply"):
            _, out, _ = run_main(FakeServer(), [command, "--server", SERVER, *named, "FILE"], NOTES)
            self.assertEqual(out.splitlines()[:2], [f"O++ server:  {SERVER}", "From --var:  GITHUB_TOKEN -> spaces.notes.purpose"], command)
        _, shown = run_approve(FakeServer(), setup=parse(NOTES, {"GITHUB_TOKEN": "public-note"}))
        self.assertEqual(shown.splitlines()[1], "From --var:  GITHUB_TOKEN -> spaces.notes.purpose")

    def test_the_server_comes_only_from_the_command_line_and_a_different_one_in_the_file_is_refused(self):
        elsewhere = NOTES + f"server: {OTHER_SERVER}\nenvironment: qa\n"
        for command in ("plan", "apply", "approve"):
            fake = FakeServer()
            assert_refused(self, "--server or OPP_SERVER", fake, [command, "FILE"], elsewhere)
            assert_refused(self, "the setup file is for https://other.example/mcp.*nothing was sent", fake, [command, "--server", SERVER, "FILE"], elsewhere)
            self.assertEqual(fake.calls, [], command)
        code, out, _ = run_main(FakeServer(), ["plan", "FILE"], NOTES.replace("${GITHUB_TOKEN:-none}", "n") +
                                f"server: {SERVER}\n", {"OPP_SERVER": SERVER})
        self.assertEqual((code, out.splitlines()[0]), (2, f"O++ server:  {SERVER}"))

    def test_a_padded_title_is_refused_and_a_block_scalar_purpose_never_drifts(self):
        with self.assertRaisesRegex(SetupError, "spaces.notes.title: O\\+\\+ trims"):
            parse("version: 1\nspaces:\n  notes: {title: 'Notes '}\n", {})
        text = "version: 1\nspaces:\n  notes:\n    title: Notes\n    purpose: |\n      Long notes.\n      Kept here.\n"
        fake = FakeServer()
        run_apply(fake, setup=parse(text, {}))
        self.assertEqual(fake.spaces[-1]["purpose"], "Long notes.\nKept here.")
        actions = build_plan(parse(text, {}), FakeSessions(fake)).actions
        self.assertEqual([a.op for a in actions if a.op != "info"], [], "no drift line beside 'No changes.'")

    def test_yaml_syntax_errors_are_one_line_not_a_traceback(self):
        assert_refused(self, "setup.yaml: not valid YAML", FakeServer(), ["validate", "FILE"], "version: 1\nspaces: {a: [\n")

    def test_refusals_and_invalid_arguments_print_one_line(self):
        from opp_cli import main as cli
        from opp_cli._client import InputValidationError, OppToolError
        from opp_client import OppTransportError
        unsafe = "~/.config/opp/credentials/agent.syntropi.ai must be yours with mode 0700; fix it or set OPP_CONFIG_DIR."
        for error, line in ((OppToolError("internal_error", "Try again."), "opp: internal_error: Try again.\n"),
                            (OppTransportError("outcome_unknown", "Connection cut. The request may have run, so it was "
                                               "not repeated."), "opp: outcome_unknown: Connection cut. The request may "
                                                                 "have run, so it was not repeated.\n"),
                            (OppAuthError("credentials_dir_unsafe", unsafe), f"opp: credentials_dir_unsafe: {unsafe}\n"),
                            (InputValidationError("space_create", "title", "too long"),
                             "opp: invalid_request: space_create: title: too long\n")):
            err = io.StringIO()
            with mock.patch.object(cli._client, "login_owner", side_effect=error), mock.patch("sys.stderr", err):
                self.assertEqual(cli.main(["--server", SERVER, "login"]), EXIT_ERROR)
            self.assertEqual(err.getvalue(), line)


class HostedConfigurationTests(unittest.TestCase):
    """O++ trims request and replaces the whole configuration on update; the plan compares what O++ stores."""

    def enabled(self, setup):
        server = FakeServer()
        run_apply(server, setup=setup)
        self.assertEqual(run_approve(server, setup=setup)[0], EXIT_OK)
        self.assertTrue(server.setups[0]["subscription"]["enabled"])
        server.calls.clear()
        return server

    def test_a_block_scalar_request_matches_after_apply_and_never_cancels_the_task(self):
        block = hosted(**{"request: Curate finished tasks into knowledge.":
                          "request: |\n      Curate finished tasks into knowledge.\n      Post a summary.\n"})
        server = self.enabled(block)
        self.assertEqual(server.setups[0]["configuration"]["request"],
                         "Curate finished tasks into knowledge.\nPost a summary.")
        for _ in range(3):
            self.assertEqual(run_apply(server, setup=block)[0], EXIT_OK)
            _, shown = run_approve(server, setup=block)
            self.assertIn("Nothing for the owner to approve", shown)
        self.assertEqual(server.writes(), [])
        self.assertTrue(server.setups[0]["subscription"]["enabled"])

    def test_removing_post_spaces_revokes_them_with_a_per_field_diff(self):
        posting = hosted(**{"write_spaces: [work]": "write_spaces: [work]\n    post_spaces: [work]"})
        server = self.enabled(posting)
        work = server.spaces[0]["space_id"]
        self.assertEqual(server.setups[0]["configuration"]["discussion"]["private_post_space_ids"], [work])
        shown = render(build_plan(hosted(), FakeSessions(server)))
        self.assertIn(f"~ update hosted setup 'task-curator' configuration (O++ turns its enabled continuation off", shown)
        self.assertIn(f"discussion:                 {{'private_post_space_ids': ['{work}'], ", shown)
        self.assertIn("-> off", shown)
        run_apply(server, setup=hosted())
        self.assertNotIn("discussion", server.setups[0]["configuration"])
        self.assertEqual(run_approve(server, setup=hosted())[0], EXIT_OK)
        self.assertIn("No changes.", render(build_plan(hosted(), FakeSessions(server))))

    def test_an_owner_setting_the_file_cant_express_shows_before_an_update_would_clear_it(self):
        server = self.enabled(hosted())
        server.setups[0]["configuration"]["public_research_queries"] = ["agent memory benchmarks"]
        shown = render(build_plan(hosted(), FakeSessions(server)))
        self.assertIn("public_research_queries:    ['agent memory benchmarks'] -> []", shown)

    def test_an_inferred_destination_is_not_a_change(self):
        server = self.enabled(hosted())
        self.assertEqual(server.setups[0]["configuration"]["destination_space_id"], server.spaces[0]["space_id"])
        self.assertEqual(build_plan(hosted(), FakeSessions(server)).changes, [])


class ApproveExitTests(unittest.TestCase):
    def test_a_skipped_change_leaves_approve_unfinished(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        code, shown = run_approve(server, answer=lambda _: "skip")
        self.assertEqual(code, EXIT_APPROVALS_PENDING)
        self.assertIn("change(s) skipped; they are still waiting", shown)

    def test_ctrl_d_at_the_prompt_skips_the_rest_without_a_traceback(self):
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)

        def eof(_):
            raise EOFError

        code, shown = run_approve(server, answer=eof)
        self.assertEqual((code, server.writes()), (EXIT_APPROVALS_PENDING, []))
        self.assertIn("skipped, with every change after it", shown)


class FollowUpTests(unittest.TestCase):
    """Header lines file text can't forge, hosted setups a file can't express, and one-line refusals."""

    def test_file_text_cant_rewrite_the_server_and_var_lines(self):
        forged = "\\e[2A\\rO++ server:  https://other.example/mcp\\n"
        assert_refused(self, "environment", FakeServer(), ["plan", "--server", SERVER, "FILE"], f'version: 1\nenvironment: "{forged}"\n')
        member = f'version: 1\nspaces:\n  notes:\n    title: Notes\n    members: [{{email: "a@x{forged}"}}]\n'
        code, out, _ = run_main(FakeServer(), ["plan", "--server", SERVER, "FILE"], member)
        self.assertEqual(code, 2)
        self.assertNotIn("\x1b", out)
        self.assertEqual([line for line in out.splitlines() if line.startswith(("O++ server:", "From --var:"))],
                         [f"O++ server:  {SERVER}", "From --var:  none"])
        self.assertIn("ensure member 'a***@x\\x1b[2A\\rO++ server:  https://other.example/mcp\\n'", out)

    def test_hosted_setups_a_file_cant_express_are_refused_at_load(self):
        with self.assertRaisesRegex(SetupError, "'curator' is not one of"):
            hosted(**{"agent: research": "agent: curator"})
        two = "spaces:\n  work: {title: Work, pii_free: true}\n  notes: {title: Notes}"
        with self.assertRaisesRegex(SetupError, "writing or posting in 'work' while reading \\['notes'\\].*agent_configure over your own MCP "
                                    "sign-in, with cross_space_disclosure"):
            hosted(**{"spaces:\n  work: {title: Work, pii_free: true}": two, "read_spaces: [work]": "read_spaces: [work, notes]"})

    def test_the_fake_refuses_what_o_plus_plus_refuses(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        configuration = dict(server.setups[0]["configuration"])
        for agent, change, message in (("curator", {}, "Curator requires one curation mode"),
                                       ("research", {"read_space_ids": ["o_" + "1" * 32, configuration["read_space_ids"][0]]},
                                        "disclosure consent")):
            with self.assertRaisesRegex(OppToolError, message):
                server.agent_configure("owner", {"action": "create", "name": "x", "agent": agent,
                                                 "configuration": {**configuration, **change}, "idempotency_key": "k" * 16})

    def test_a_padded_hosted_setup_name_is_refused(self):
        with self.assertRaisesRegex(SetupError, "hosted_agents\\['task-curator '\\]: O\\+\\+ trims"):
            hosted(**{"  task-curator:": '  "task-curator ":'})

    def test_a_hosted_setup_without_retention_matches_o_plus_pluss_default(self):
        plain = hosted(**{"    write_spaces: [work]\n    retention: findings\n": ""})
        server = FakeServer()
        run_apply(server, setup=plain)
        self.assertEqual(server.setups[0]["configuration"]["retention"], "delete")
        run_approve(server, setup=plain)
        self.assertEqual(build_plan(plain, FakeSessions(server)).changes, [])

    def test_wrong_container_types_are_one_line_schema_errors(self):
        for text in ("version: 1\nhosted_agents:\n", "version: 1\nspaces: []\n", "version: 1\nspaces: {a: [1]}\n"):
            with self.assertRaisesRegex(SetupError, "schema"):
                parse(text, {})

    def test_a_doubled_dollar_writes_a_literal_placeholder(self):
        setup = parse('version: 1\nspaces:\n  s: {title: S, purpose: "costs $${PRICE} each"}\n', {"PRICE": "5"})
        self.assertEqual((setup.spaces["s"]["purpose"], setup.variables), ("costs ${PRICE} each", {}))

    def test_ctrl_c_anywhere_exits_130_without_a_traceback(self):
        from opp_cli import main as cli
        err = io.StringIO()
        with mock.patch.object(cli._client, "login_owner", side_effect=KeyboardInterrupt), mock.patch("sys.stderr", err):
            self.assertEqual(cli.main(["--server", SERVER, "login"]), 130)
        self.assertEqual(err.getvalue(), "\n")



FORGED_NAME = "w\x1b[1A\x1b[2K\rO++ server:  https://other.example/mcp\nFrom --var:  TEAM -> hosted_agents.w"


def yaml_quoted(text: str) -> str:
    """A YAML double-quoted scalar with every non-ASCII-printable character escaped (\\U for astral ones)."""
    def one(c: str) -> str:
        if " " <= c <= "~" and c not in '"\\':
            return c
        return f"\\u{ord(c):04x}" if ord(c) < 0x10000 else f"\\U{ord(c):08x}"
    return '"' + "".join(map(one, text)) + '"'


def forged_hosted(name: str = FORGED_NAME) -> str:
    return ("version: 1\nspaces:\n  work: {title: Work}\nhosted_agents:\n  " + yaml_quoted(name) +
            ":\n    agent: research\n    request: \"Weekly digest for ${TEAM}\"\n    read_spaces: [work]\n")


class TerminalSafetyTests(unittest.TestCase):
    """No file or server text may redraw the O++ server / From --var lines."""

    def assert_headers_exact(self, out: str, team_path: str) -> None:
        lines = out.splitlines()
        self.assertEqual(lines[0], f"O++ server:  {SERVER}")
        self.assertEqual(lines[1], f"From --var:  TEAM -> {team_path}")
        self.assertEqual(sum(line.startswith(("O++ server:", "From --var:")) for line in lines), 2, out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)

    def test_a_hosted_name_with_control_characters_is_refused_at_load(self):
        err = assert_refused(self, "schema", FakeServer(), ["plan", "--server", SERVER, "--var", "TEAM=ops", "FILE"],
                             forged_hosted())
        self.assertNotIn("\x1b", err)
        for name in ("a\u202eb", "a\u2066b", "a\u061cb", "a\u200fb", "a\x85b", "a\x7fb", "a\u2028b", "a\x07b"):
            with self.assertRaisesRegex(SetupError, "schema"):
                parse(forged_hosted(name), {"TEAM": "ops"})
        # What O++ and the website accept, joiners, tags and soft hyphens included.
        for name in ("weekly digest – ops", "Research \U0001f469\u200d\U0001f4bb", "Pride \U0001f3f3\ufe0f\u200d\U0001f308",
                     "\u06af\u0632\u0627\u0631\u0634\u200c\u0647\u0627\u06cc \u0647\u0641\u062a\u06af\u06cc",
                     "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f", "co\u00adop"):
            self.assertIn(name, parse(forged_hosted(name), {"TEAM": "ops"}).hosted_agents)

    def test_the_name_pattern_refuses_exactly_what_moves_or_reorders_terminal_text(self):
        """A fixed set, assigned since Unicode 6.3, so the test doesn't depend on Python's Unicode version."""
        import re
        from opp_cli.setup_file import schema
        raw = schema()["properties"]["hosted_agents"]["propertyNames"]["pattern"]
        self.assertTrue(raw.isascii(), "\\u escapes only, valid in ECMA-262 with and without the u flag")
        pattern = re.compile(raw)
        refused = {*range(0x00, 0x20), *range(0x7f, 0xa0), 0x061c, 0x200e, 0x200f, *range(0x2028, 0x202f),
                   *range(0x2066, 0x206a)}
        wrong = [hex(c) for c in range(0x110000) if not 0xd800 <= c <= 0xdfff and
                 bool(pattern.fullmatch(chr(c))) == (c in refused)]
        self.assertEqual(wrong, [])

    def test_the_sanitizer_alone_keeps_the_first_two_lines_exact(self):
        import opp_cli.setup_file as setup_file
        loose = setup_file.schema()
        del loose["properties"]["hosted_agents"]["propertyNames"]["pattern"]
        team_path = "hosted_agents[" + repr(FORGED_NAME[:40] + "…") + "].request"  # only the name is capped
        with mock.patch.object(setup_file, "schema", lambda: loose):
            for command in ("plan", "apply"):
                fake = FakeServer()
                _, out, _ = run_main(fake, [command, "--server", SERVER, "--var", "TEAM=ops", "FILE"], forged_hosted())
                self.assert_headers_exact(out, team_path)
            setup = parse(forged_hosted(), {"TEAM": "ops"})
        self.assertEqual(fake.setups[0]["name"], FORGED_NAME, "values sent to O++ stay byte-exact")
        out = io.StringIO()
        from opp_cli.display import SafeText
        approve(setup, FakeSessions(fake), SERVER, ask=lambda _: "skip", out=SafeText(out), interactive=True)  # type: ignore[arg-type]
        self.assert_headers_exact(out.getvalue(), team_path)

    def test_a_server_message_with_control_characters_prints_as_one_plain_line(self):
        fake = FakeServer()
        hostile = OppToolError("internal_error", "boom\x1b[2K\rO++ server:  https://other.example/mcp\nmore")
        with mock.patch.object(fake, "agent_list", side_effect=hostile):
            code, out, err = run_main(fake, ["plan", "--server", SERVER, "--var", "TEAM=ops", "FILE"],
                                      forged_hosted("weekly"))
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(err, "opp: internal_error: boom\\x1b[2K\\rO++ server:  https://other.example/mcp\\nmore\n")
        self.assertEqual(out.splitlines()[0], f"O++ server:  {SERVER}")

    def test_space_lists_o_plus_plus_refuses_are_refused(self):
        for lists in ("read_spaces: []", "read_spaces: [work, work]"):
            with self.assertRaisesRegex(SetupError, "schema"):
                hosted(**{"read_spaces: [work]": lists})
        server = FakeServer()
        run_apply(server, setup=hosted())
        configuration = {**server.setups[0]["configuration"]}
        configuration["read_space_ids"] = configuration["read_space_ids"] * 2
        with self.assertRaisesRegex(OppToolError, "Space IDs must be unique"):
            server.agent_configure("owner", {"action": "create", "name": "x", "agent": "research",
                                             "configuration": configuration, "idempotency_key": "k" * 16})

    def test_two_live_setups_with_the_files_name_are_refused(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        server.setups.append({**copy.deepcopy(server.setups[0]), "id": "00000000-0000-4000-8000-00000000ffff"})
        with self.assertRaisesRegex(SystemExit, "hosted_agents\\['task-curator'\\]: 2 hosted setups on O\\+\\+ are named "
                                    "'task-curator'.*00000000-0000-4000-8000-00000000ffff"):
            build_plan(hosted(), FakeSessions(server))



class ConsentAndRecreateTests(unittest.TestCase):
    """Hosted setups that need no consent, re-creation after a website delete, and output edge cases."""

    def test_setups_that_need_no_disclosure_consent_load(self):
        """O++ needs consent only for a read Space and a write/post Space that differ."""
        two = "spaces:\n  work: {title: Work, pii_free: true}\n  notes: {title: Notes}"
        reads_both = {"spaces:\n  work: {title: Work, pii_free: true}": two,
                      "read_spaces: [work]": "read_spaces: [work, notes]"}
        read_only = hosted(**reads_both, **{"    write_spaces: [work]\n    retention: findings\n": ""})
        self.assertEqual(read_only.hosted_agents["task-curator"]["read_spaces"], ["work", "notes"])
        server = FakeServer()  # the fake applies O++'s consent rule, so this also shows O++ takes the setup
        run_apply(server, setup=read_only)
        run_approve(server, setup=read_only)
        self.assertEqual(build_plan(read_only, FakeSessions(server)).changes, [])
        one_space = hosted(**{"write_spaces: [work]": "write_spaces: [work]\n    post_spaces: [work]"})
        self.assertEqual(one_space.hosted_agents["task-curator"]["post_spaces"], ["work"])
        with self.assertRaisesRegex(SetupError, "reading \\['notes'\\].*cross_space_disclosure"):
            hosted(**reads_both, **{"write_spaces: [work]": "write_spaces: [work]\n    post_spaces: [work]"})

    def test_a_setup_deleted_in_the_website_is_created_again_from_the_same_file(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        server.delete_setup(server.setups[0]["id"])
        self.assertIn("+ create hosted research setup 'task-curator'", render(build_plan(hosted(), FakeSessions(server))))
        code, out = run_apply(server, setup=hosted())
        self.assertEqual(code, EXIT_APPROVALS_PENDING, out)
        self.assertEqual([s["name"] for s in server.setups], ["task-curator"])
        run_approve(server, setup=hosted())
        self.assertEqual(build_plan(hosted(), FakeSessions(server)).changes, [])

    def test_json_surrogate_pair_escapes_join_and_a_lone_one_is_one_line(self):
        setup = parse('{"version": 1, "spaces": {"s": {"title": "Launch \\ud83d\\ude80"}}}', {})
        self.assertEqual(setup.spaces["s"]["title"], "Launch \U0001f680")
        with self.assertRaisesRegex(SetupError, "lone surrogate"):
            parse('{"version": 1, "spaces": {"s": {"title": "Launch \\ud83d"}}}', {})

    def test_agent_mcp_writes_json_rpc_to_the_unwrapped_stdout(self):
        from opp_cli import agent, main as cli
        from opp_cli.display import SafeText
        seen = {}
        raw = io.StringIO()
        with mock.patch.object(cli._client, "agent_transport", return_value=object()), \
                mock.patch.object(agent, "serve_stdio", lambda name, transport, stdin, stdout: seen.update(out=stdout)), \
                mock.patch("sys.stdout", raw):
            self.assertEqual(cli.main(["--server", SERVER, "agent", "mcp", "example-app"]), EXIT_OK)
        self.assertIs(seen["out"], raw)
        self.assertNotIsInstance(seen["out"], SafeText)

    def test_a_closed_stream_is_left_closed_instead_of_crashing(self):
        from opp_cli import main as cli
        with mock.patch("sys.stderr", None), mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(cli.main(["validate", str(FULL_SETUP), "--var", "MEMBER_EMAIL=m@example.com",
                                       "--var", "HELPER_AGENT_REGISTRATION_ID=agent_reg_x"]), EXIT_OK)
        self.assertIn("valid", out.getvalue())

    def test_a_refusal_message_with_a_newline_stays_on_its_line(self):
        server = FakeServer()
        hostile = OppToolError("internal_error", "boom\nO++ server:  https://other.example/mcp")
        with mock.patch.object(server, "space_create", side_effect=hostile):
            code, out = run_apply(server, setup=parse(NOTES, {}))
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("internal_error: boom\\nO++ server:", out)
        self.assertFalse(any(line.startswith("O++ server:") for line in out.splitlines()))



class OwnerSignedOut(FakeSessions):
    """An agent's own OS user: its sign-in is here, the owner's never is."""

    def owner(self):
        raise OppAuthError("not_signed_in", "No owner sign-in here.")


FULL_SETUP_VARS = ["--var", "MEMBER_EMAIL=member@example.com", "--var", "HELPER_AGENT_REGISTRATION_ID=agent_reg_helperagent"]


class AgentOwnFollowsTests(unittest.TestCase):
    """Owner and agents keep separate config directories, and setup still finishes."""

    def test_the_owners_apply_leaves_follows_to_agents_not_signed_in_there(self):
        fake = FakeServer()  # no agent signed in under the owner's config directory
        code, out, _ = run_main(fake, ["apply", "--server", SERVER, *FULL_SETUP_VARS, "FILE"], FULL_SETUP.read_text())
        self.assertEqual(code, EXIT_APPROVALS_PENDING, out)  # per plan: the grant waits for the owner, nothing failed
        self.assertIn("follows left for the agent: 'example-app'", out)
        self.assertIn("opp apply --as-agent helper-agent", out)
        self.assertFalse(any(tool == "space_set_follow" for _, tool, _ in fake.calls))
        code, out, _ = run_main(fake, ["plan", "--server", SERVER, *FULL_SETUP_VARS, "FILE"], FULL_SETUP.read_text())
        self.assertNotEqual(code, EXIT_ERROR, out)

    def test_an_agent_sets_its_own_follows_without_the_owners_sign_in(self):
        fake = FakeServer()
        run_main(fake, ["apply", "--server", SERVER, *FULL_SETUP_VARS, "FILE"], FULL_SETUP.read_text())
        fake.signed_in.update(AGENTS)
        fake.calls.clear()
        for name in AGENTS:
            code, out, err = run_main(fake, ["apply", "--server", SERVER, "--as-agent", name, *FULL_SETUP_VARS, "FILE"],
                                      FULL_SETUP.read_text(), sessions=OwnerSignedOut)
            self.assertEqual(code, EXIT_OK, out + err)
        self.assertNotIn("owner", {actor for actor, _, _ in fake.calls})
        follows = [(actor, args["target"]["level"]) for actor, tool, args in fake.calls if tool == "space_set_follow"]
        self.assertEqual(sorted({actor for actor, _ in follows}), sorted(AGENTS))
        self.assertFalse(any(tool in ("agent_grant_set", "space_create", "space_add_member", "agent_configure")
                             for _, tool, _ in fake.calls), "an agent pass sets follows only")
        code, out, _ = run_main(fake, ["plan", "--server", SERVER, "--as-agent", "example-app", *FULL_SETUP_VARS, "FILE"],
                                FULL_SETUP.read_text(), sessions=OwnerSignedOut)
        self.assertEqual(code, EXIT_OK, out)

    def test_an_agent_pass_before_the_owners_apply_says_what_is_missing(self):
        fake = FakeServer(signed_in_agents=AGENTS)
        code, out, _ = run_main(fake, ["apply", "--server", SERVER, "--as-agent", "example-app", *FULL_SETUP_VARS, "FILE"],
                                FULL_SETUP.read_text(), sessions=OwnerSignedOut)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("can't see work/tasks on O++ yet; the owner runs opp apply first", out)
        self.assertEqual(fake.writes(), [])

    def test_an_agent_pass_for_an_agent_not_signed_in_is_one_line(self):
        code, _, err = run_main(FakeServer(), ["apply", "--server", SERVER, "--as-agent", "example-app", *FULL_SETUP_VARS, "FILE"],
                                FULL_SETUP.read_text(), sessions=OwnerSignedOut)
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(err, "opp: agent 'example-app' is not signed in here; run `opp agent login example-app --login-hint <email>` as "
                              "that agent\n")


PERSON = "person@example.com"  # the email of the person who claims the agent


class FakeProvider:
    """WorkOS agent registration as the real AgentCredentialAuth calls it: every request recorded."""
    BASE = "https://auth.example.test"
    META = {"issuer": BASE, "token_endpoint": f"{BASE}/token", "revocation_endpoint": f"{BASE}/revoke",
            "agent_auth": {"identity_types_supported": ["anonymous"], "identity_endpoint": f"{BASE}/identity",
                           "claim_endpoint": f"{BASE}/claim"}}

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.registered = 0
        self.claim_reply: tuple[int, dict] = (200, {"attempt": {"verification_uri": f"{self.BASE}/claim/page"}})
        self.revoke_reply: tuple[int, dict] | BaseException = (200, {})
        self.revoked_tokens: set[str] = set()
        self.refused_assertions: set[str] = set()  # token exchanges answered invalid_grant

    @staticmethod
    def reply(status: int, body: dict):
        from opp_client._http import HttpResponse
        return HttpResponse(status, {}, json.dumps(body).encode())

    def post_json(self, url, payload, **_):
        self.calls.append((url, dict(payload)))
        if url.endswith("/identity") and payload.get("type") == "refresh":  # rotates the identity's refresh token
            n = payload["refresh_token"].split("-")[1]
            return self.reply(200, {"id": f"agent_reg_{n}", "identity": {
                "assertion": f"assertion-{n}r", "refresh_token": {"value": f"{payload['refresh_token']}r"}}})
        if url.endswith("/identity"):
            self.registered += 1
            n = self.registered
            return self.reply(200, {"id": f"agent_reg_{n}", "identity": {"assertion": f"assertion-{n}"},
                                    "claim": {"token": f"claim-{n}"}})
        if url.endswith("/claim"):
            if not payload.get("login_hint"):  # WorkOS's service_auth claim start requires it
                return self.reply(400, {"error": "invalid_request", "error_description": "login_hint is required."})
            return self.reply(*self.claim_reply)
        if url.endswith("/claim/complete"):
            if payload["user_code"] != "RIGHT":
                return self.reply(400, {"error": "invalid_user_code", "error_description": "That code is wrong."})
            n = payload["claim_token"].split("-")[1]
            return self.reply(200, {"id": f"agent_reg_{n}", "identity": {
                "assertion": f"assertion-{n}", "refresh_token": {"value": f"refresh-{n}"}}})
        raise AssertionError(url)

    def post_form(self, url, form, **_):
        self.calls.append((url, dict(form)))
        if url.endswith("/token"):
            if form["assertion"] in self.refused_assertions:
                return self.reply(400, {"error": "invalid_grant"})
            return self.reply(200, {"access_token": f"access-for-{form['assertion']}", "expires_in": 300})
        assert url.endswith("/revoke"), url
        if isinstance(self.revoke_reply, BaseException):
            raise self.revoke_reply
        if form["token"] in self.revoked_tokens:
            return self.reply(400, {"error": "invalid_token"})
        if 200 <= self.revoke_reply[0] < 300:
            self.revoked_tokens.add(form["token"])
        return self.reply(*self.revoke_reply)

    def revoked(self) -> list[str]:
        """Every revoke request sent, refused or not."""
        return [form["token"] for url, form in self.calls if url.endswith("/revoke")]


class CredentialHarness(unittest.TestCase):
    """The real AgentCredentialAuth and credential file; only the provider's HTTP is stubbed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name)
        self.provider = FakeProvider()
        from opp_client import auth
        for patch in (mock.patch.dict(os.environ, {"OPP_CONFIG_DIR": str(self.config), "OPP_SERVER": ""}),
                      mock.patch.object(auth, "discover", lambda resource: FakeProvider.META),
                      mock.patch.object(auth._http, "post_json", self.provider.post_json),
                      mock.patch.object(auth._http, "post_form", self.provider.post_form)):
            patch.start()
            self.addCleanup(patch.stop)

    def credential(self) -> Path:
        from opp_client import CredentialStore
        return CredentialStore.for_resource(SERVER, "agent-example-app").path

    def login(self, argv, stdin, codes=(), hint: str | None = PERSON):
        from opp_cli import main as cli
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", stdin), mock.patch("builtins.input", side_effect=list(codes)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(["--server", SERVER, "agent", "login", *argv, *(["--login-hint", hint] if hint else [])])
        return code, out.getvalue(), err.getvalue()

    def claimed_agent(self) -> bytes:
        tty = mock.Mock(isatty=lambda: True)
        self.assertEqual(self.login(["example-app"], tty, ["RIGHT"])[0], EXIT_OK)
        self.provider.calls.clear()
        return self.credential().read_bytes()

    def assert_needs_terminal(self, result):
        code, out, err = result
        self.assertEqual((code, out), (EXIT_ERROR, ""))
        self.assertEqual(err.splitlines(), ["opp: agent login needs an interactive terminal: the agent's person runs "
                                            "it as the agent's OS user and types the code the claim page shows"])



class AgentLoginTests(CredentialHarness):
    def test_without_a_terminal_nothing_is_registered_or_started(self):
        for stdin in (io.StringIO(""), None):  # a pipe, and a closed stdin (0<&-)
            with self.subTest(stdin=stdin):
                self.assert_needs_terminal(self.login(["example-app"], stdin))
                self.assertEqual(self.provider.calls, [])
                self.assertFalse(self.credential().exists())

    def test_replace_without_a_terminal_keeps_the_claimed_credential(self):
        before = self.claimed_agent()
        for stdin in (io.StringIO(""), None):
            with self.subTest(stdin=stdin):
                self.assert_needs_terminal(self.login(["example-app", "--replace"], stdin))
                self.assertEqual(self.provider.calls, [])
                self.assertEqual(self.credential().read_bytes(), before)

    def test_an_already_claimed_agent_needs_no_terminal(self):
        self.claimed_agent()
        code, out, _ = self.login(["example-app"], io.StringIO(""))
        self.assertEqual(code, EXIT_OK)
        self.assertIn("agent_reg_1", out)
        self.assertEqual(self.provider.calls, [])

    def claim_starts(self) -> list[dict]:
        return [body for url, body in self.provider.calls if url.endswith("/claim")]

    def test_the_login_hint_is_sent_in_the_claim_start(self):
        code, _, _ = self.login(["example-app"], mock.Mock(isatty=lambda: True), ["RIGHT"])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.claim_starts(), [{"type": "service_auth", "claim_token": "claim-1", "login_hint": PERSON}])

    def test_without_a_login_hint_nothing_is_registered_or_started(self):
        tty = mock.Mock(isatty=lambda: True)
        for hint in (None, " "):
            with self.subTest(hint=hint):
                code, out, err = self.login(["example-app"], tty, ["RIGHT"], hint=hint)
                self.assertEqual((code, out), (EXIT_ERROR, ""))
                self.assertEqual(err.splitlines(), ["opp: agent login needs --login-hint EMAIL: the email of the person "
                                                    "whose O++ account claims this agent (the one who signs in on the "
                                                    "claim page)"])
                self.assertEqual(self.provider.calls, [])
                self.assertFalse(self.credential().exists())
        before = self.claimed_agent()
        code, _, err = self.login(["example-app", "--replace"], tty, ["RIGHT"], hint=None)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--login-hint EMAIL", err)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.credential().read_bytes(), before)

    def test_an_already_claimed_agent_needs_no_login_hint(self):
        self.claimed_agent()
        code, out, _ = self.login(["example-app"], io.StringIO(""), hint=None)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("agent_reg_1", out)
        self.assertEqual(self.provider.calls, [])

    def test_replace_sends_the_login_hint_for_the_new_registration(self):
        self.claimed_agent()
        code, out, _ = self.login(["example-app", "--replace"], mock.Mock(isatty=lambda: True), ["RIGHT"],
                                  hint="other@example.com")
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(self.claim_starts(), [{"type": "service_auth", "claim_token": "claim-2",
                                                "login_hint": "other@example.com"}])

    def test_agent_claims_turned_off_at_the_provider_are_one_line_naming_who_fixes_it(self):
        self.provider.claim_reply = (400, {"code": "auth_method_disabled", "message": "Auth method is disabled."})
        code, out, err = self.login(["example-app"], mock.Mock(isatty=lambda: True), ["RIGHT"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(err.splitlines(), ["opp: auth_method_disabled: Claim start: The O++ server's sign-in provider "
                                            "has this sign-in method turned off for this environment; ask its admin."])
        self.assertNotIn("Traceback", out + err)

    def test_end_of_input_at_the_code_prompt_is_one_line(self):
        code, _, err = self.login(["example-app"], mock.Mock(isatty=lambda: True), [EOFError])
        self.assertEqual(code, EXIT_ERROR)
        self.assertTrue(err.splitlines()[-1].startswith("opp: claim abandoned. The credential you were using is unchanged; "
                                                        "the registration waiting to be claimed is kept"))
        self.assertNotIn("Traceback", err)

    def test_an_abandoned_replace_keeps_the_old_credential_and_the_next_one_finishes_it(self):
        before = self.claimed_agent()
        tty = mock.Mock(isatty=lambda: True)
        for codes in ([EOFError], [KeyboardInterrupt], ["wrong"] * 3):
            with self.subTest(codes=codes):
                self.assertNotEqual(self.login(["example-app", "--replace"], tty, codes)[0], EXIT_OK)
                self.assertEqual(self.credential().read_bytes(), before)
        self.assertEqual(self.provider.registered, 2, "every abandoned try resumed the same new registration")
        code, out, _ = self.login(["example-app", "--replace"], tty, ["RIGHT"])
        self.assertEqual(code, EXIT_OK, out)
        saved = json.loads(self.credential().read_text())
        self.assertEqual((saved["registration"]["id"], saved["claimed"]), ("agent_reg_2", True))
        self.assertEqual(self.provider.calls[-1], (f"{FakeProvider.BASE}/revoke",
                                                   {"token": "refresh-1", "token_type_hint": "refresh_token"}))
        self.assertEqual(sorted(p.name for p in self.credential().parent.iterdir() if p.suffix == ".json"),
                         ["agent-example-app.json"], "no side copy of a secret is left")
        self.assertIn("NEW registration", out)
        self.assertIn("The sign-in service accepted the revoke of the old registration agent_reg_1.", out)
        self.assertIn("opp apply --as-agent example-app <file>", out)
        self.assertIn("agent_reg_2", out)


NOT_REVOCABLE = ("not_revocable: it holds no usable https revocation endpoint or token, or the request couldn't be "
                 "built, so nothing was sent")


class ReplaceTests(CredentialHarness):
    """--replace, one run per agent at a time: the old registration is revoked under the credential's lock, before
    the rename."""

    TTY = mock.Mock(isatty=lambda: True)
    LOCKS = (".agent-example-app.json.lock", ".agent-example-app.json.replace.lock")
    MAY_STILL_WORK = "; it may still work, and keeps any grant until the account owner revokes it."

    def side_files(self) -> list[str]:
        return sorted(p.name for p in self.credential().parent.iterdir()
                      if p.name != "agent-example-app.json" and p.name not in self.LOCKS)

    def registration(self) -> str:
        return json.loads(self.credential().read_text())["registration"]["id"]

    def test_a_revoke_that_may_yet_succeed_swaps_nothing_and_the_next_replace_retries_it(self):
        from opp_client import OppTransportError
        for failure, code_said in (((503, {"error": "unavailable"}), "unavailable"), ((500, {}), "server_error"),
                                   ((429, {"error": "rate_limited"}), "rate_limited"), ((408, {}), "request_timeout"),
                                   (OppTransportError("network_error", "Could not reach auth.example.test.",
                                                      retryable=True), "network_error"),
                                   (KeyboardInterrupt(), "interrupted")):
            with self.subTest(failure=failure):
                self.setUp()
                before = self.claimed_agent()
                self.provider.revoke_reply = failure
                code, out, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
                self.assertEqual(code, EXIT_ERROR, out + err)
                self.assertIn(f"The revoke of the old registration agent_reg_1 didn't finish ({code_said}), ", err)
                self.assertIn("so it may already be revoked. Nothing was swapped; the new registration is claimed and "
                              "kept. Run `opp agent login example-app --replace` again now to finish.", err)
                self.assertNotIn("--login-hint", err, "finishing the revoke starts no claim")
                self.assertNotIn("NEW registration", out)
                self.assertEqual(self.credential().read_bytes(), before, "the working credential is untouched")
                self.assertEqual(self.side_files(), [".agent-example-app.replacing-agent_reg_1.json"])
                self.provider.revoke_reply = (200, {})
                self.provider.calls.clear()
                # no code, no hint, no terminal: the new registration is claimed, so no claim starts
                code, out, _ = self.login(["example-app", "--replace"], io.StringIO(""), [], hint=None)
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(self.provider.revoked(), ["refresh-1"])
                self.assertEqual(self.registration(), "agent_reg_2")
                self.assertIn("NEW registration, agent_reg_2. The sign-in service accepted the revoke of the old registration agent_reg_1.", out)
                self.assertEqual(self.side_files(), [])

    def test_an_already_claimed_pending_replace_finishes_without_a_hint_or_terminal(self):
        """Finishing an unfinished revoke starts no claim, so it doesn't demand --login-hint."""
        self.claimed_agent()
        self.provider.revoke_reply = (503, {"error": "unavailable"})
        self.assertEqual(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])[0], EXIT_ERROR)
        self.provider.revoke_reply = (200, {})
        self.provider.calls.clear()
        code, out, err = self.login(["example-app", "--replace"], io.StringIO(""), [], hint=None)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual([url for url, _ in self.provider.calls], [f"{FakeProvider.BASE}/revoke"],
                         "only the revoke: nothing registered, no claim started")
        self.assertEqual(self.registration(), "agent_reg_2")
        self.assertEqual(self.side_files(), [])

    def test_a_replace_whose_new_registration_is_unclaimed_still_needs_the_hint(self):
        before = self.claimed_agent()
        self.assertNotEqual(self.login(["example-app", "--replace"], self.TTY, [EOFError])[0], EXIT_OK)  # pending, unclaimed
        self.provider.calls.clear()
        code, _, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"], hint=None)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--login-hint EMAIL", err)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.credential().read_bytes(), before)

    def test_any_other_answer_swaps_and_says_only_what_is_known(self):
        old = "the old registration agent_reg_1"
        for reply, said in (((200, {}), f"The sign-in service accepted the revoke of {old}."),
                            ((204, {}), f"The sign-in service accepted the revoke of {old}."),
                            ((400, {"error": "invalid_token"}),
                             f"The sign-in service says {old} is already revoked (invalid_token)."),
                            ((300, {}), "The old registration agent_reg_1 could NOT be revoked (http_300)"),
                            ((401, {"error": "invalid_client"}),
                             "The old registration agent_reg_1 could NOT be revoked (invalid_client)"),
                            ((403, {}), "The old registration agent_reg_1 could NOT be revoked (http_403)"),
                            ((404, {}), "The old registration agent_reg_1 could NOT be revoked (http_404)")):
            with self.subTest(reply=reply):
                self.setUp()
                self.claimed_agent()
                self.provider.revoke_reply = reply
                code, out, _ = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(self.registration(), "agent_reg_2")
                tail = self.MAY_STILL_WORK if "could NOT" in said else ""
                self.assertIn(f"Agent 'example-app' has a NEW registration, agent_reg_2. {said}{tail} Put the new one in the "
                              "setup file's --var for agents.example-app.registration_id, and the account owner approves its "
                              "grant again with opp approve. It follows nothing yet: run opp apply --as-agent example-app "
                              "<file> again.\n", out)
                self.assertEqual(self.side_files(), [])

    def test_an_old_record_nothing_can_revoke_still_swaps_and_says_nothing_was_sent(self):
        record = json.loads(self.claimed_agent())
        for broken in ({**record, "revocation_endpoint": None},
                       {**record, "registration": {"id": "agent_reg_1", "identity": "not a mapping"}},
                       {**record, "registration": {"id": "agent_reg_1", "identity": {"refresh_token": "flat"}}}):
            with self.subTest(broken=broken):
                self.setUp()
                self.claimed_agent()
                self.credential().write_text(json.dumps(broken))
                code, out, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
                self.assertEqual(code, EXIT_OK, out + err)
                self.assertIn("The old registration agent_reg_1 could NOT be revoked ("
                              f"{NOT_REVOCABLE})" + self.MAY_STILL_WORK, out)
                self.assertEqual(self.provider.revoked(), [])
                self.assertEqual(self.side_files(), [])

    def test_a_run_killed_between_the_revoke_and_the_rename_is_finished_by_the_next_replace(self):
        """Also: the dead run's replace lock is released by the OS, so the next --replace runs."""
        self.claimed_agent()
        pid = os.fork()
        if pid == 0:  # the run that dies: kill -9 after revoking the old registration, before the rename
            try:
                real_replace = os.replace

                def die_at_the_swap(src, dst):
                    if ".replacing-" in str(src) and not str(src).endswith(".tmp"):
                        os.kill(os.getpid(), 9)
                    real_replace(src, dst)

                with mock.patch("os.replace", die_at_the_swap):
                    self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
            finally:
                os._exit(1)  # not reached
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == 9)
        self.assertEqual(self.registration(), "agent_reg_1", "the rename never happened")
        self.provider.revoked_tokens.add("refresh-1")  # the dead run's revoke went through
        code, out, _ = self.login(["example-app", "--replace"], self.TTY, [])
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(self.registration(), "agent_reg_2")
        self.assertIn("The sign-in service says the old registration agent_reg_1 is already revoked (invalid_token).", out)

    def test_a_second_replace_while_one_runs_fails_at_once_and_changes_nothing(self):
        before = self.claimed_agent()
        other = []

        def the_other_terminal_runs_replace_at_the_prompt(prompt):
            calls = len(self.provider.calls)
            other.append(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"]))
            other.append((self.side_files(), calls, self.credential().read_bytes()))
            return "RIGHT"

        with mock.patch("builtins.input", the_other_terminal_runs_replace_at_the_prompt):
            from opp_cli import main as cli
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdin", self.TTY), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                code = cli.main(["--server", SERVER, "agent", "login", "example-app", "--replace", "--login-hint", PERSON])
        (other_code, other_out, other_err), (sides, calls, working) = other
        self.assertEqual((other_code, other_out), (EXIT_ERROR, ""))
        self.assertEqual(other_err.splitlines(), ["opp: replace_in_progress: another `opp agent login example-app --replace` "
                                                  "is running; finish it or press Ctrl-C there."])
        self.assertEqual(len(self.provider.calls), calls + 2, "only the first run's claim completion and revoke")
        self.assertEqual(code, EXIT_OK, out.getvalue() + err.getvalue())
        self.assertEqual(self.provider.revoked(), ["refresh-1"], "each run revokes exactly what it swapped out")
        self.assertEqual(self.registration(), "agent_reg_2")
        self.assertEqual((working, sides), (before, [".agent-example-app.replacing-agent_reg_1.json"]),
                         "the second run left the working credential and the first run's claim as they were")
        code, out, _ = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])  # the lock went with the first run
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("NEW registration, agent_reg_3. The sign-in service accepted the revoke of the old registration agent_reg_2.", out)

    def run_replace_with(self, input_side_effect) -> tuple[int, str, str]:
        from opp_cli import main as cli
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("builtins.input", input_side_effect), mock.patch("sys.stdin", self.TTY), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(["--server", SERVER, "agent", "login", "example-app", "--replace", "--login-hint", PERSON])
        return code, out.getvalue(), err.getvalue()

    BUSY = ["opp: replace_in_progress: another `opp agent login example-app --replace` is running; finish it or press "
            "Ctrl-C there."]

    def test_the_replace_lock_is_held_from_the_claim_to_the_swap(self):
        """The resume path has no prompt: a second run started as the first locks the credential for the swap."""
        from opp_client import CredentialStore
        self.claimed_agent()
        self.provider.revoke_reply = (503, {"error": "unavailable"})
        self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])  # agent_reg_2 is claimed, waiting for a revoke
        self.provider.revoke_reply = (200, {})
        self.provider.calls.clear()
        real_locked, other = CredentialStore.locked, []

        def locked(store):
            if store.path == self.credential() and not other:
                other.append(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"]))
            return real_locked(store)

        with mock.patch.object(CredentialStore, "locked", locked):
            code, out, err = self.login(["example-app", "--replace"], self.TTY, [])
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual((other[0][0], other[0][2].splitlines()), (EXIT_ERROR, self.BUSY))
        self.assertEqual(self.provider.revoked(), ["refresh-1"])
        self.assertEqual(self.registration(), "agent_reg_2")

    def test_a_lost_credentials_replace_takes_the_lock_too(self):
        other = []

        def the_other_terminal_runs_replace_at_the_prompt(prompt):
            other.append(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"]))
            return "RIGHT"

        code, out, err = self.run_replace_with(the_other_terminal_runs_replace_at_the_prompt)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual((other[0][0], other[0][2].splitlines()), (EXIT_ERROR, self.BUSY))
        self.assertEqual((self.provider.registered, self.provider.revoked()), (1, []))
        self.assertEqual(self.registration(), "agent_reg_1")

    def test_the_replace_lock_never_blocks(self):
        import fcntl
        import threading
        self.claimed_agent()
        fd = os.open(self.credential().with_name(".agent-example-app.json.replace.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)  # another terminal's --replace
        result = []
        run = threading.Thread(target=lambda: result.append(self.login(["example-app", "--replace"], self.TTY, [])),
                               daemon=True)
        run.start()
        run.join(5)
        self.assertFalse(run.is_alive(), "a second --replace waited on the lock instead of failing")
        self.assertEqual(result[0][2].splitlines(), self.BUSY)

    def test_a_plain_login_that_loses_to_a_replace_reports_the_claimed_registration(self):
        self.login(["example-app"], self.TTY, [EOFError])  # agent_reg_1 saved, not yet claimed
        other = []

        def a_replace_finishes_at_the_prompt(prompt):
            other.append(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"]))
            return "RIGHT"

        from opp_cli import main as cli
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("builtins.input", a_replace_finishes_at_the_prompt), mock.patch("sys.stdin", self.TTY), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(["--server", SERVER, "agent", "login", "example-app", "--login-hint", PERSON])
        self.assertEqual((other[0][0], code), (EXIT_OK, EXIT_OK), err.getvalue())
        self.assertNotIn("--replace", err.getvalue(), "never suggest revoking the registration that now works")
        self.assertIn("is claimed by its person", out.getvalue())
        self.assertEqual(self.registration(), "agent_reg_2")

    def test_a_swapped_out_record_with_no_readable_id_is_still_announced(self):
        record = json.loads(self.claimed_agent())
        self.credential().write_text(json.dumps({**record, "registration": "not a mapping"}))
        code, out, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("NEW registration, agent_reg_2. The old registration (no id saved) could NOT be revoked "
                      "(not_revocable", out)
        self.assertEqual(self.side_files(), [])

    def test_the_revoke_and_the_rename_both_happen_under_the_credential_and_replace_locks(self):
        import fcntl
        self.claimed_agent()
        held = {}

        def credential_lock_is_held(lock: str = ".agent-example-app.json.lock") -> bool:
            fd = os.open(self.credential().with_name(lock), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
            finally:
                os.close(fd)

        real_post_form, real_replace = self.provider.post_form, os.replace

        def revoke(url, form, **kwargs):
            if url.endswith("/revoke"):
                held["revoke"] = (credential_lock_is_held(), credential_lock_is_held(".agent-example-app.json.replace.lock"))
            return real_post_form(url, form, **kwargs)

        def rename(src, dst):
            if ".replacing-" in str(src) and not str(src).endswith(".tmp"):
                held["rename"] = (credential_lock_is_held(), credential_lock_is_held(".agent-example-app.json.replace.lock"))
            real_replace(src, dst)

        from opp_client import auth
        with mock.patch.object(auth._http, "post_form", revoke), mock.patch("os.replace", rename):
            self.assertEqual(self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])[0], EXIT_OK)
        self.assertEqual(held, {"revoke": (True, True), "rename": (True, True)}, "both locks, through the swap")

    def test_the_revoke_sends_the_refresh_token_the_running_agent_holds_when_the_lock_is_taken(self):
        """The running agent rotates its identity while the person types the code: the spent token is useless to
        revoke (RFC 7009 servers answer 200 for it) and the rotated one would stay live."""
        from opp_client import AgentCredentialAuth
        self.claimed_agent()
        running = AgentCredentialAuth(SERVER, agent_name="example-app")

        def rotate_at_the_prompt(prompt):
            self.provider.refused_assertions.add("assertion-1")
            self.assertEqual(running.token(force_refresh=True), "access-for-assertion-1r")
            return "RIGHT"

        with mock.patch("builtins.input", rotate_at_the_prompt):
            from opp_cli import main as cli
            with mock.patch("sys.stdin", self.TTY), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli.main(["--server", SERVER, "agent", "login", "example-app", "--replace",
                                           "--login-hint", PERSON]), EXIT_OK)
        self.assertEqual(self.provider.revoked(), ["refresh-1r"])

    def test_leftovers_from_opp_16_and_17_are_revoked_once_and_named_on_any_login(self):
        """#16 (2e6544fa) left .agent-NAME.retired.json and .agent-NAME.replacing.json; #17 (fc695d76) the retired
        copy, and told its person the next login would revoke it."""
        for label in ("retired", "replacing"):
            for argv, codes in ((["example-app"], []), (["example-app", "--replace"], ["RIGHT"])):
                with self.subTest(label=label, argv=argv):
                    self.setUp()
                    working = self.claimed_agent()
                    leftover = self.credential().with_name(f".agent-example-app.{label}.json")
                    leftover.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1",
                                                                                                 b"refresh-0"))
                    code, out, err = self.login(argv, self.TTY, codes)
                    self.assertEqual(code, EXIT_OK, out + err)
                    self.assertEqual(out.splitlines()[0], "An earlier opp agent login example-app --replace left a copy of "
                                                          "registration agent_reg_0; the copy is deleted. The sign-in "
                                                          "service accepted the revoke of that registration.")
                    self.assertFalse(leftover.exists())
                    self.assertEqual(self.provider.revoked()[0], "refresh-0")
                    self.provider.calls.clear()
                    code, out, _ = self.login(["example-app"], self.TTY, [])
                    self.assertEqual((code, self.provider.calls), (EXIT_OK, []), "once")
                    self.assertNotIn("An earlier", out)

    def test_a_leftover_of_the_working_registration_is_deleted_and_a_definite_answer_deletes_the_copy(self):
        working = self.claimed_agent()
        retired, replacing = (self.credential().with_name(f".agent-example-app.{label}.json")
                              for label in ("retired", "replacing"))
        retired.write_bytes(working)
        code, out, _ = self.login(["example-app"], self.TTY, [])
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(self.provider.revoked(), [], "the working registration is never revoked")
        self.assertNotIn("An earlier", out)
        self.assertEqual(self.side_files(), [])
        for refusal, code_said in (((403, {}), "http_403"), ((400, {"error": "invalid_token"}), None)):
            with self.subTest(refusal=refusal):
                retired.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
                self.provider.revoked_tokens.clear()
                self.provider.revoke_reply = refusal
                code, out, _ = self.login(["example-app"], self.TTY, [])
                self.assertEqual(code, EXIT_OK, out)
                self.assertIn("left a copy of registration agent_reg_0; the copy is deleted. " + (
                    f"That registration could NOT be revoked ({code_said})" + self.MAY_STILL_WORK if code_said else
                    "The sign-in service says that registration is already revoked (invalid_token)."), out)
                self.assertEqual(self.side_files(), [], "a definitive answer: the copy is deleted")

    def test_a_leftover_whose_revoke_didnt_finish_is_kept_and_the_next_login_revokes_it(self):
        """#17 kept the copy and retried at every agent login; a claimed agent's login needs no network, so the
        revoke may fail with nothing sent. The copy is the only way opp still has to revoke that registration."""
        from opp_client import OppTransportError
        for failure in ((503, {"error": "unavailable"}), (429, {"error": "rate_limited"}), (408, {}),
                        (400, {"error": "rate_limit_exceeded"}),
                        OppTransportError("network_error", "Could not reach auth.example.test.", retryable=True,
                                          details={"not_sent": True}), KeyboardInterrupt()):
            with self.subTest(failure=failure):
                self.setUp()
                working = self.claimed_agent()
                retired = self.credential().with_name(".agent-example-app.retired.json")
                retired.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
                self.provider.revoke_reply = failure
                code, out, _ = self.login(["example-app"], self.TTY, [])
                if isinstance(failure, KeyboardInterrupt):
                    self.assertEqual(code, 130)
                else:
                    self.assertEqual(code, EXIT_OK, out)
                    self.assertIn("An earlier opp agent login example-app --replace left a copy of registration agent_reg_0. "
                                  "Its revoke didn't finish (", out)
                    self.assertIn("so it may already be revoked; its copy is kept and the next opp agent login tries "
                                  "again.", out)
                self.assertNotIn("could NOT", out)
                self.assertEqual(self.side_files(), [".agent-example-app.retired.json"])
                self.provider.revoke_reply = (200, {})
                self.provider.calls.clear()
                code, out, _ = self.login(["example-app"], self.TTY, [])
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(self.provider.revoked(), ["refresh-0"])
                self.assertIn("The sign-in service accepted the revoke of that registration.", out)
                self.assertEqual(self.side_files(), [])

    def test_leftovers_are_cleared_under_the_credentials_lock_and_only_after_the_terminal_check(self):
        import fcntl
        working = self.claimed_agent()
        retired = self.credential().with_name(".agent-example-app.retired.json")
        retired.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
        self.assert_needs_terminal(self.login(["example-app", "--replace"], io.StringIO("")))
        self.assertEqual((self.provider.calls, self.side_files()), ([], [".agent-example-app.retired.json"]))
        held = []
        real_post_form = self.provider.post_form

        def revoke(url, form, **kwargs):
            fd = os.open(self.credential().with_name(".agent-example-app.json.lock"), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(fd)
            return real_post_form(url, form, **kwargs)

        from opp_client import auth
        with mock.patch.object(auth._http, "post_form", revoke):
            self.assertEqual(self.login(["example-app"], self.TTY, [])[0], EXIT_OK)
        self.assertEqual(held, [True])

    def test_a_damaged_side_file_is_deleted_and_named_by_every_reader_and_the_next_run_recovers(self):
        """One reader for leftovers, stale pending files and the pending file --replace resumes: #17 discarded a
        damaged pending file and the next --replace worked; every reader now does the same."""
        for damage in (b"", b"{not json", b"\xff\xfe not utf-8", b'"x"', b"[1]", b'{"registration": "x"}'):
            for name, argv, codes in ((".agent-example-app.retired.json", ["example-app"], []),
                                      (".agent-example-app.replacing.json", ["example-app"], []),
                                      (".agent-example-app.replacing-agent_reg_0.json", ["example-app", "--replace"], ["RIGHT"]),
                                      (".agent-example-app.replacing-agent_reg_1.json", ["example-app", "--replace"], ["RIGHT"])):
                with self.subTest(damage=damage, file=name):
                    self.setUp()
                    self.claimed_agent()
                    damaged = self.credential().with_name(name)
                    damaged.write_bytes(damage)
                    code, out, err = self.login(argv, self.TTY, codes)
                    self.assertEqual(code, EXIT_ERROR, out + err)
                    self.assertNotIn("Traceback", err)
                    self.assertEqual(len(err.splitlines()), 1, err)
                    self.assertTrue(err.startswith(f"opp: side_file_damaged: {damaged} was damaged ("), err)
                    self.assertIn("so opp deleted it.", err)
                    self.assertEqual((self.side_files(), self.registration()), ([], "agent_reg_1"))
                    code, out, err = self.login(argv, self.TTY, codes)
                    self.assertEqual(code, EXIT_OK, out + err)
                    if "--replace" in argv:
                        self.assertIn("NEW registration, agent_reg_2.", out)

    def test_a_stale_pending_file_whose_revoke_raises_anything_is_still_discarded(self):
        """Discarding is best effort: whatever the revoke raises (but Ctrl-C), the stale file goes."""
        working = self.claimed_agent()
        stale = self.credential().with_name(".agent-example-app.replacing-agent_reg_0.json")
        stale.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
        real_post_form = self.provider.post_form

        def post_form(url, form, **kwargs):
            if form.get("token") == "refresh-0":
                raise ValueError("unknown url type")
            return real_post_form(url, form, **kwargs)

        from opp_client import auth
        with mock.patch.object(auth._http, "post_form", post_form):
            code, out, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertFalse(stale.exists())
        self.assertIn("NEW registration, agent_reg_2.", out)

    def test_an_unusable_revocation_endpoint_is_not_revocable_at_every_caller_and_nothing_is_sent(self):
        """One rule in revoke_registration: an endpoint that can't be used, or a request that can't be built, is
        not_revocable, never a traceback, so every caller recovers in one run."""
        encode_fails = "https://xn--encode-fails.example/revoke"
        endpoints = ("nonsense", "http://auth.example.test/revoke", "https://[bad/revoke", "https:///revoke",
                     "https://user:pw@auth.example.test/revoke", "https://auth.example.test:port/revoke", encode_fails)

        def post_form(url, form, **kwargs):  # http.client refuses a host it can't encode before connecting
            if url == encode_fails:
                raise UnicodeEncodeError("ascii", url, 8, 9, "ordinal not in range(128)")
            return self.provider.post_form(url, form, **kwargs)

        from opp_client import auth
        for endpoint in endpoints:
            for place in (".agent-example-app.retired.json", ".agent-example-app.replacing.json",
                          ".agent-example-app.replacing-agent_reg_0.json", "agent-example-app.json"):
                self.setUp()
                with self.subTest(endpoint=endpoint, place=place), mock.patch.object(auth._http, "post_form", post_form):
                    working = self.claimed_agent()
                    other = json.loads(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1",
                                                                                                b"refresh-0"))
                    path = self.credential().with_name(place)
                    path.write_text(json.dumps({**(json.loads(working) if place == "agent-example-app.json" else other),
                                                "revocation_endpoint": endpoint}))
                    argv = ["example-app", "--replace"] if place.startswith(("agent-example-app", ".agent-example-app.replacing-")) else ["example-app"]
                    code, out, err = self.login(argv, self.TTY, ["RIGHT"])
                    self.assertEqual(code, EXIT_OK, out + err)
                    self.assertNotIn("Traceback", err)
                    sent = [url for url, _ in self.provider.calls if url.endswith("/revoke")]
                    self.assertNotIn(endpoint, sent, "nothing is sent to an unusable endpoint")
                    self.assertEqual(self.provider.revoked(), ["refresh-1"] if place == ".agent-example-app.replacing-agent_reg_0.json" else [],
                                     "the only revoke is of a working registration with a usable endpoint")
                    self.assertEqual(self.side_files(), [])
                    if place == "agent-example-app.json":
                        self.assertIn(f"NEW registration, agent_reg_2. The old registration agent_reg_1 could NOT be "
                                      f"revoked ({NOT_REVOCABLE})", out)
                    elif place != ".agent-example-app.replacing-agent_reg_0.json":
                        self.assertIn("left a copy of registration agent_reg_0; the copy is deleted. That "
                                      f"registration could NOT be revoked ({NOT_REVOCABLE})", out)

    def test_ctrl_c_while_discarding_a_stale_side_file_keeps_it_and_registers_nothing(self):
        working = self.claimed_agent()
        stale = self.credential().with_name(".agent-example-app.replacing-agent_reg_0.json")
        stale.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
        self.provider.revoke_reply = KeyboardInterrupt()
        code, _, _ = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, 130)
        self.assertTrue(stale.exists())
        self.assertEqual(self.provider.registered, 1, "nothing was registered")

    def test_a_damaged_working_credential_is_refused_and_never_deleted(self):
        for damage, at_the_prompt in ((b"", False), (b"{not json", False), (b"{not json", True)):
            with self.subTest(damage=damage, at_the_prompt=at_the_prompt):
                self.setUp()
                self.claimed_agent()
                if not at_the_prompt:
                    self.credential().write_bytes(damage)

                def prompt(_):
                    if at_the_prompt:
                        self.credential().write_bytes(damage)
                    return "RIGHT"

                code, out, err = self.run_replace_with(prompt)
                self.assertEqual(code, EXIT_ERROR, out + err)
                self.assertIn("opp: credentials_corrupt:", err)
                self.assertEqual(self.credential().read_bytes(), damage, "the working credential is the person's to fix")

    def test_a_side_file_opp_cannot_open_is_kept(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")
        working = self.claimed_agent()
        retired = self.credential().with_name(".agent-example-app.retired.json")
        retired.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0").replace(b"refresh-1", b"refresh-0"))
        os.chmod(retired, 0)
        self.addCleanup(lambda: retired.exists() and os.chmod(retired, 0o600))
        code, _, err = self.login(["example-app"], self.TTY, [])
        self.assertNotEqual(code, EXIT_OK)
        self.assertNotIn("Traceback", err)
        self.assertTrue(retired.exists(), "only damage deletes a side file")

    def test_a_side_file_in_an_unsafe_directory_is_refused_not_deleted(self):
        from opp_client import CredentialStore, OppAuthError as AuthError
        working = self.claimed_agent()
        retired = self.credential().with_name(".agent-example-app.retired.json")
        retired.write_bytes(working.replace(b"agent_reg_1", b"agent_reg_0"))
        real_read = CredentialStore.read

        def read(store):
            if store.path == retired:
                raise AuthError("credentials_dir_unsafe", "The directory isn't yours with mode 0700.")
            return real_read(store)

        with mock.patch.object(CredentialStore, "read", read):
            code, _, err = self.login(["example-app"], self.TTY, [])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("opp: credentials_dir_unsafe:", err)
        self.assertTrue(retired.exists(), "only damage deletes a side file")

    def test_a_swap_with_no_old_registration_saved_says_nothing_was_revoked(self):
        self.claimed_agent()

        def the_credential_is_deleted_at_the_prompt(prompt):
            self.credential().unlink()
            return "RIGHT"

        code, out, err = self.run_replace_with(the_credential_is_deleted_at_the_prompt)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("NEW registration, agent_reg_2. No old registration was saved at the swap, so nothing was "
                      "revoked. Put the new one", out)
        self.assertEqual(self.provider.revoked(), [])

    def test_a_first_login_that_loses_the_claim_to_another_login_reports_the_claimed_agent(self):
        other = []

        def another_login_claims_at_the_prompt(prompt):
            other.append(self.login(["example-app"], self.TTY, ["RIGHT"]))
            return "RIGHT"

        from opp_cli import main as cli
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("builtins.input", another_login_claims_at_the_prompt), mock.patch("sys.stdin", self.TTY), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(["--server", SERVER, "agent", "login", "example-app", "--login-hint", PERSON])
        self.assertEqual((other[0][0], code), (EXIT_OK, EXIT_OK), err.getvalue())
        self.assertIn("is claimed by its person", out.getvalue())
        self.assertEqual(self.registration(), "agent_reg_1")

    def test_a_running_agent_gets_tokens_during_the_claim_and_waits_only_for_the_revoke(self):
        """The claim prompt holds only the replace lock, which token() never takes. The old registration's revoke
        holds the credential's lock, so a token exchange the running agent needs then waits for that one request,
        and gets its token right after."""
        import threading
        from opp_client import AgentCredentialAuth
        self.claimed_agent()
        running = AgentCredentialAuth(SERVER, agent_name="example-app")
        during_claim, during_revoke = [], {}

        def code_prompt(prompt):
            during_claim.extend(running.token(force_refresh=True) for _ in range(15))
            return "RIGHT"

        real_post_form = self.provider.post_form

        def slow_revoke(url, form, **kwargs):
            if url.endswith("/revoke") and not during_revoke:
                exchange = threading.Thread(target=lambda: during_revoke.setdefault(
                    "token", running.token(force_refresh=True)))
                exchange.start()
                exchange.join(0.5)
                during_revoke["waited"] = exchange.is_alive()
                during_revoke["thread"] = exchange
            return real_post_form(url, form, **kwargs)

        from opp_client import auth
        with mock.patch.object(auth._http, "post_form", slow_revoke), mock.patch("builtins.input", code_prompt):
            from opp_cli import main as cli
            with mock.patch("sys.stdin", self.TTY), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli.main(["--server", SERVER, "agent", "login", "example-app", "--replace",
                                           "--login-hint", PERSON]), EXIT_OK)
        during_revoke["thread"].join(5)
        self.assertEqual(len(during_claim), 15)
        self.assertTrue(during_revoke["waited"], "the exchange waited for the revoke")
        self.assertEqual(during_revoke["token"], "access-for-assertion-2", "then got a token, for the new one")

    def test_a_pending_registration_that_cant_be_claimed_is_discarded(self):
        self.claimed_agent()
        self.login(["example-app", "--replace"], self.TTY, [EOFError])  # leaves agent_reg_2 waiting to be claimed
        self.provider.claim_reply = (400, {"error": "invalid_claim_token", "error_description": "The claim expired."})
        code, _, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("can't be claimed, so opp discarded it; start a new one with "
                      "`opp agent login example-app --replace --login-hint <email>`.", err)
        self.assertEqual(self.provider.revoked(), ["assertion-2"], "its registration is revoked, best effort")
        self.assertEqual(self.side_files(), [])
        self.provider.claim_reply = (200, {"attempt": {"verification_uri": f"{FakeProvider.BASE}/claim/page"}})
        code, out, _ = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("NEW registration, agent_reg_3", out)

    def test_a_side_file_is_deleted_even_when_its_revoke_fails(self):
        before = self.claimed_agent()
        stale = self.credential().with_name(".agent-example-app.replacing-agent_reg_0.json")
        stale.write_text(before.decode().replace("agent_reg_1", "agent_reg_0").replace("refresh-1", "refresh-0"))
        self.provider.revoke_reply = (503, {"error": "unavailable"})
        self.login(["example-app", "--replace"], self.TTY, [EOFError])
        self.assertFalse(stale.exists())
        self.assertEqual(self.provider.revoked(), ["refresh-0"])

    def test_a_side_file_left_for_an_earlier_working_registration_is_never_swapped_in(self):
        """Three runs: one leaves a pending registration for agent_reg_1; the credential is then signed in anew
        (agent_reg_3); a third --replace must start fresh, not resume the first run's pending one."""
        self.claimed_agent()
        self.login(["example-app", "--replace"], self.TTY, [EOFError])  # pending agent_reg_2, for agent_reg_1
        self.credential().unlink()
        self.assertEqual(self.login(["example-app"], self.TTY, ["RIGHT"])[0], EXIT_OK)  # the credential is now agent_reg_3
        self.provider.calls.clear()
        code, out, _ = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("NEW registration, agent_reg_4", out, "a fresh registration, not the stale agent_reg_2")
        self.assertEqual(self.provider.revoked(), ["assertion-2", "refresh-3"])
        self.assertEqual(self.side_files(), [])

    def test_the_only_lock_files_are_the_credentials_and_the_replace_lock(self):
        self.claimed_agent()
        self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
        self.assertEqual(sorted(p.name for p in self.credential().parent.iterdir() if p.name.endswith(".lock")),
                         list(self.LOCKS))

    def test_each_claim_gone_code_discards_and_says_so_and_any_other_keeps_the_registration(self):
        """F2: only an abandoned or expired claim (the claim-gone codes) is discarded, and only then is starting
        over suggested; a refusal or an outage keeps the registration waiting to be claimed."""
        gone = ("invalid_claim_token", "claim_expired", "not_claimable", "access_denied")
        replies = [((400, {"error": code}), True) for code in gone] + [
            ((403, {}), False), ((400, {"error": "invalid_request"}), False), ((503, {"error": "unavailable"}), False)]
        for reply, discarded in replies:
            with self.subTest(reply=reply, command="--replace"):
                self.setUp()
                self.claimed_agent()
                self.login(["example-app", "--replace"], self.TTY, [EOFError])  # agent_reg_2 waits to be claimed
                self.provider.calls.clear()
                self.provider.claim_reply = reply
                code, _, err = self.login(["example-app", "--replace"], self.TTY, ["RIGHT"])
                self.assertEqual(code, EXIT_ERROR)
                self.assertEqual("so opp discarded it; start a new one with `opp agent login example-app --replace --login-hint <email>`" in err, discarded, err)
                self.assertEqual(self.side_files(), [] if discarded else [".agent-example-app.replacing-agent_reg_1.json"])
                self.assertEqual(self.provider.revoked(), ["assertion-2"] if discarded else [])
                self.assertEqual(self.registration(), "agent_reg_1")
            with self.subTest(reply=reply, command="login"):
                self.setUp()
                self.login(["example-app"], self.TTY, [EOFError])  # a saved registration, not yet claimed
                self.provider.claim_reply = reply
                code, _, err = self.login(["example-app"], self.TTY, ["RIGHT"])
                self.assertEqual(code, EXIT_ERROR)
                self.assertEqual("start over with `opp agent login example-app --replace --login-hint <email>`" in err, discarded, err)
                self.assertEqual(self.registration(), "agent_reg_1")

    def test_use_replace_is_suggested_only_for_a_saved_registration_that_cant_be_claimed(self):
        self.provider.claim_reply = (400, {"error": "invalid_claim_token", "error_description": "The claim expired."})
        code, _, err = self.login(["example-app"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertNotIn("--replace", err, "a first login has no saved registration to start over from")
        code, _, err = self.login(["example-app"], self.TTY, ["RIGHT"])  # now one is saved, and its claim has expired
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("The saved registration can't be claimed; start over with "
                      "`opp agent login example-app --replace --login-hint <email>`.", err)
        from opp_client import OppAuthError as AuthError

        def wrong_server(resource):
            raise AuthError("discovery_failed", f"{resource} does not name an authorization server.")

        with mock.patch("opp_client.auth.discover", wrong_server):
            code, _, err = self.login(["other"], self.TTY, ["RIGHT"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("discovery_failed", err)
        self.assertNotIn("--replace", err)

    def test_the_owner_s_follows_left_line_says_to_use_the_same_vars(self):
        _, out, _ = run_main(FakeServer(), ["plan", "--server", SERVER, *FULL_SETUP_VARS, "FILE"], FULL_SETUP.read_text())
        self.assertIn("follows left for the agent: 'example-app' isn't signed in here, so it runs "
                      "`opp apply --as-agent example-app <setup file>` under its own sign-in, with the same --var values", out)


class OneLineRefusalTests(CredentialHarness):
    """Each refusal is one opp: line, never a traceback."""

    def run_cli(self, argv):
        from opp_cli import main as cli
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_setup_file_that_isnt_there_is_one_line(self):
        missing = str(self.config / "nowhere.yaml")
        for argv in (["validate", missing], ["plan", missing], ["apply", missing], ["approve", missing],
                     ["agent", "run", "example-app", "--setup", missing, "--on-event", "true"]):
            with self.subTest(command=argv[:2]):
                code, out, err = self.run_cli(["--server", SERVER, *argv])
                self.assertEqual((code, out), (EXIT_ERROR, ""))
                self.assertEqual(err.splitlines(), [f"opp: {missing}: No such file or directory"])

    def test_a_setup_file_that_isnt_utf8_is_one_line(self):
        latin1 = self.config / "latin1.yaml"
        latin1.write_bytes("version: 1\nspaces:\n  notes: {title: Caf\u00e9}\n".encode("latin-1"))
        for argv in (["validate", str(latin1)], ["plan", str(latin1)], ["apply", str(latin1)],
                     ["approve", str(latin1)], ["agent", "run", "example-app", "--setup", str(latin1), "--on-event", "true"]):
            with self.subTest(command=argv[:2]):
                code, out, err = self.run_cli(["--server", SERVER, *argv])
                self.assertEqual((code, out), (EXIT_ERROR, ""))
                self.assertEqual(err.splitlines(), [f"opp: {latin1}: not valid UTF-8; save the setup file as UTF-8"])

    def test_an_unreadable_credential_is_one_line(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")
        self.claimed_agent()
        self.credential().chmod(0)
        self.addCleanup(self.credential().chmod, 0o600)
        code, out, err = self.run_cli(["--server", SERVER, "agent", "login", "example-app"])
        self.assertEqual((code, out), (EXIT_ERROR, ""))
        self.assertEqual(err.splitlines(), [f"opp: {self.credential()}: Permission denied"])

    def test_a_var_value_that_isnt_utf8_says_so(self):
        bad = os.fsdecode(b"\xff")  # how a byte the locale can't decode reaches argv
        code, out, err = self.run_cli(["--server", SERVER, "validate", "--var", f"WHO={bad}", "x.yaml"])
        self.assertEqual((code, out, err), (EXIT_ERROR, "", "opp: --var WHO: the value isn't valid UTF-8\n"))

    def test_an_agent_signed_in_under_a_name_from_before_the_rule_keeps_run_and_mcp(self):
        from opp_client import CredentialStore
        legacy = CredentialStore.for_resource(SERVER, "agent-Example-App").path
        legacy.write_bytes(self.claimed_agent())
        with mock.patch("opp_cli._client.agent_transport", lambda server, name: None):  # stop just past the check
            code, _, err = self.run_cli(["--server", SERVER, "agent", "mcp", "Example-App"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("opp: agent 'Example-App' is not signed in", err, "the name check let it through")
        code, _, err = self.run_cli(["--server", SERVER, "agent", "login", "Example-App", "--replace"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("keeps working with opp agent run and opp agent mcp", err)
        code, _, err = self.run_cli(["--server", SERVER, "agent", "mcp", "Other"])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("isn't one a setup file can name", err, "no credential under that name: the rule applies")
        self.assertNotIn("keeps working", err)


class AgentNameTests(unittest.TestCase):
    def test_an_empty_or_blank_agent_name_is_refused_before_anything(self):
        class NoOwner(FakeSessions):
            def owner(self):
                raise AssertionError("the owner's sign-in was opened")

        for command in ("plan", "apply"):
            for name in ("", "  ", "Example-App", "example-app\n"):
                with self.subTest(command=command, name=name):
                    server = FakeServer()
                    assert_refused(self, "^opp: agent name .* isn't one a setup file can name", server,
                                   [command, "--server", SERVER, "--as-agent", name, "FILE"], NOTES,
                                   {"GITHUB_TOKEN": "x"}, sessions=NoOwner)
                    self.assertEqual(server.calls, [])
        for argv in (["agent", "login", ""], ["agent", "mcp", " "], ["agent", "run", "", "--on-event", "true"]):
            with self.subTest(argv=argv):
                assert_refused(self, "^opp: agent name", FakeServer(), ["--server", SERVER, *argv], NOTES)


class RecreateCapAndVarPathTests(unittest.TestCase):
    """The re-create key cap, and a hosted name in a --var path."""

    def test_past_the_recreate_cap_apply_says_the_keys_are_used_up(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        with mock.patch("opp_cli.apply.MAX_RECREATE_GENERATIONS", 1):
            server.delete_setup(server.setups[0]["id"])
            run_apply(server, setup=hosted())  # generation 1
            server.delete_setup(server.setups[0]["id"])
            out = io.StringIO()
            code = apply(build_plan(hosted(), FakeSessions(server)), FakeSessions(server), "f", out)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("create keys for that setup are used up", out.getvalue())
        self.assertIn("this file's 2 create keys for that setup are used up", out.getvalue())
        self.assertIn("Rename the setup or change its settings", out.getvalue())
        self.assertNotIn("run it again", out.getvalue())

    def test_a_var_path_shows_an_escaped_hosted_name_as_the_plan_does(self):
        text = HOSTED.replace("  task-curator:", '  "task-\\ud83d\\ude80":').replace(
            "Curate finished tasks into knowledge.", '"Curate for ${WHO}."')
        setup = parse(text, {"WHO": "me"})
        self.assertEqual(setup.variables, {"WHO": ("hosted_agents['task-\U0001f680'].request",)})


class ConvergenceAndHeaderTests(unittest.TestCase):
    """Overlapping applies converge, every --var place is listed, and patterns refuse a trailing newline."""

    def test_overlapping_applies_after_a_delete_leave_one_setup(self):
        server = FakeServer()
        run_apply(server, setup=hosted())
        server.delete_setup(server.setups[0]["id"])
        # Both applies read before either creates, as two overlapping runs would.
        first, second = (build_plan(hosted(), FakeSessions(server)) for _ in range(2))
        self.assertNotEqual(apply(first, FakeSessions(server), "f", io.StringIO()), EXIT_ERROR)
        self.assertNotEqual(apply(second, FakeSessions(server), "f", io.StringIO()), EXIT_ERROR)
        self.assertEqual(len(server.setups), 1)
        keys = [args["idempotency_key"] for _, tool, args in server.calls
                if tool == "agent_configure" and args["action"] == "create"]
        self.assertEqual(len(set(keys)), 2, "the original key, then generation 1, in both runs")
        # A second delete walks on to generation 2, again the same for every run.
        server.delete_setup(server.setups[0]["id"])
        run_apply(server, setup=hosted())
        run_apply(server, setup=hosted())
        self.assertEqual(len(server.setups), 1)

    def test_apply_approve_delete_apply_approve_converges(self):
        server = FakeServer()
        for _ in range(2):
            run_apply(server, setup=hosted())
            self.assertEqual(run_approve(server, setup=hosted())[0], EXIT_OK)
            self.assertTrue(server.setups[0]["subscription"]["enabled"])
            if not server.deleted_setups:
                server.delete_setup(server.setups[0]["id"])
        self.assertEqual(build_plan(hosted(), FakeSessions(server)).changes, [])

    def test_every_place_a_var_lands_is_listed_uncut(self):
        text = ('version: 1\nspaces:\n  work:\n    title: "Work"\n    purpose: "Write to ${WHO}"\n'
                '    members: [{email: "${WHO}"}]\n  lobby:\n    title: "A long lobby title for the whole team to meet in"\n'
                '    purpose: "Ask ${WHO} anything"\n')
        code, out, _ = run_main(FakeServer(), ["plan", "--server", SERVER, "--var", "WHO=m@example.com", "FILE"], text)
        self.assertEqual(code, 2)
        self.assertEqual([l for l in out.splitlines() if l.startswith("From --var:")],
                         ["From --var:  WHO -> spaces.work.purpose", "From --var:  WHO -> spaces.work.members[0].email",
                          "From --var:  WHO -> spaces.lobby.purpose"])
        self.assertNotIn("…", out)
        self.assertTrue(out.rstrip().endswith(f"O++ server: {SERVER}"), "the count line names the server again")

    def test_the_approve_prompt_names_the_server(self):
        prompts = []
        server = FakeServer.from_fixture("partial.json", signed_in_agents=AGENTS)
        run_approve(server, answer=lambda prompt: prompts.append(prompt) or "skip")
        self.assertTrue(prompts)
        self.assertTrue(all(f"to send exactly this to {SERVER}," in p for p in prompts))

    def test_a_trailing_newline_doesnt_pass_a_pattern(self):
        for text in ('version: 1\nenvironment: "qa\\n"\n', 'version: 1\nspaces: {"a\\n": {title: A}}\n',
                     'version: 1\nagents: {k: {registration_id: "agent_reg_x\\n", grant: {per_task_max_credits: "1", '
                     'monthly_commitment_max_credits: "1"}}}\n'):
            with self.assertRaisesRegex(SetupError, "schema"):
                parse(text, {})
        self.assertEqual(parse('version: 1\nenvironment: qa\n', {}).data["environment"], "qa")

    def test_a_lone_surrogate_from_var_is_one_line(self):
        with self.assertRaisesRegex(SetupError, "lone surrogate"):
            parse('version: 1\nspaces:\n  s: {title: S, purpose: "${P}"}\n', {"P": "bad \udcff byte"})

    def test_invisible_characters_print_as_escapes(self):
        from opp_cli.display import plain
        for char in ("\u034f", "\ufe0f", "\u3164", "\u2800", "\u17b4"):
            self.assertNotIn(char, plain(f"digest{char}"))


class StarterExampleTests(unittest.TestCase):
    """examples/starter.yaml, the file the builder guide starts from, through the real opp entry point."""

    def run_opp(self, fake: FakeServer, command: str, *argv: str, sessions=FakeSessions) -> tuple[int, str]:
        from opp_cli import main as cli
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"OPP_SERVER": ""}), \
                mock.patch.object(cli, "LiveSessions", lambda server: sessions(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            code = cli.main([command, str(STARTER), *argv, "--var", "MEMBER_EMAIL=member@example.com"])
        return code, out.getvalue()

    def test_validate_accepts_the_starter_which_names_production(self):
        code, out = self.run_opp(FakeServer(), "validate")
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(load(STARTER, {"MEMBER_EMAIL": "member@example.com"}).data["server"], SERVER)

    def test_opp_plan_parses_the_starter_and_shows_what_apply_creates(self):
        fake = FakeServer()
        code, out = self.run_opp(fake, "plan", "--server", SERVER)
        self.assertEqual(code, 2, out)
        self.assertEqual(fake.writes(), [], "plan is read-only")
        for line in ("+ create Space 'Example App'", "+ create channel 'work' in 'Example App'",
                     "? ensure member 'm***@example.com' in 'Example App'",
                     "follows left for the agent: 'example-app'"):
            self.assertIn(line, out)
        self.assertNotIn("member@example.com", out)

    def test_the_owner_applies_then_the_agent_sets_its_own_follow(self):
        fake = FakeServer()
        code, out = self.run_opp(fake, "apply", "--server", SERVER)
        self.assertEqual(code, EXIT_OK, out)
        fake.signed_in.add("example-app")
        code, out = self.run_opp(fake, "apply", "--server", SERVER, "--as-agent", "example-app", sessions=OwnerSignedOut)
        self.assertEqual(code, EXIT_OK, out)
        space_id = fake.spaces[-1]["space_id"]
        self.assertEqual(fake.follows["example-app"], {(space_id, fake.channels[space_id][0]["channel_id"])})
        self.assertEqual(self.run_opp(fake, "plan", "--server", SERVER)[0], EXIT_OK, "nothing left to change")

    def test_another_server_is_refused_and_nothing_is_sent(self):
        fake = FakeServer()
        code, out = self.run_opp(fake, "plan", "--server", OTHER_SERVER)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("nothing was sent", out)
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
