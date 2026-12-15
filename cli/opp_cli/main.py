"""The `opp` command line."""

from __future__ import annotations

import argparse
import os
import sys
from typing import TYPE_CHECKING, Sequence

from . import __version__, _client
from .display import SafeText, plain
from .apply import EXIT_ERROR, EXIT_OK

EXIT_INTERRUPTED = 130  # the shell's convention for Ctrl-C
from .setup_file import Setup, SetupError, is_key, load

if TYPE_CHECKING:
    from .agent import EventRunner
    from .plan import Plan


class LiveSessions:
    """Typed tools as the owner and as each linked agent, each session opened once per run."""

    def __init__(self, server: str):
        self.server = server
        self._owner: _client.OppTools | None = None
        self._agents: dict[str, _client.OppTools | None] = {}

    def owner(self) -> _client.OppTools:
        if self._owner is None:
            self._owner = _client.OppTools(_client.owner_transport(self.server))
        return self._owner

    def agent(self, name: str) -> _client.OppTools | None:
        if name not in self._agents:
            transport = _client.agent_transport(self.server, name)
            self._agents[name] = None if transport is None else _client.OppTools(transport)
        return self._agents[name]


PLAN_EXIT_CHANGES = 2


def _server(args: argparse.Namespace, setup: Setup | None = None) -> str:
    """Only --server or OPP_SERVER: a setup file may be agent-written, so it never picks where the owner acts."""
    server = args.server or os.environ.get("OPP_SERVER")
    if not server:
        raise SystemExit("opp: name the O++ server with --server or OPP_SERVER (never taken from a setup file)")
    named = setup.data.get("server") if setup else None
    if named and named.rstrip("/") != server.rstrip("/"):
        raise SystemExit(f"opp: the setup file is for {plain(named)}, but the server you chose is {plain(server)}; "
                         "nothing was sent")
    return server


def _variables(pairs: Sequence[str]) -> dict[str, str]:
    """--var values only; the environment is never read, so it can't leak into server-side text."""
    variables: dict[str, str] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator:
            raise SystemExit(f"opp: --var takes NAME=VALUE, got {pair!r}")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:  # a byte the locale couldn't decode reaches Python as a lone surrogate
            raise SystemExit(f"opp: --var {plain(name)}: the value isn't valid UTF-8") from None
        variables[name] = value
    return variables


def _load(args: argparse.Namespace) -> Setup:
    try:
        return load(args.file, _variables(args.var))
    except SetupError as error:
        raise SystemExit(f"opp: {args.file}: {error}") from error
    except UnicodeDecodeError:
        raise SystemExit(f"opp: {args.file}: not valid UTF-8; save the setup file as UTF-8") from None


def cmd_login(args: argparse.Namespace) -> int:
    _client.login_owner(_server(args))
    print("Signed in as the account owner.")
    print("This sign-in is stored in your opp config directory. Any agent running as this same OS user can read it\n"
          "and act as you, including approving its own grants. Run opp login and opp approve as a separate OS user,\n"
          "or on a separate device, from your agents.")
    return EXIT_OK


NEEDS_TERMINAL = ("opp: agent login needs an interactive terminal: the agent's person runs it as the agent's OS user "
                  "and types the code the claim page shows")


NEEDS_LOGIN_HINT = ("opp: agent login needs --login-hint EMAIL: the email of the person whose O++ account claims "
                    "this agent (the one who signs in on the claim page)")


def _has_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()  # stdin is None when it was closed (0<&-)


def _read_claim_code(prompt: str) -> str:
    if not _has_terminal():
        raise SystemExit(NEEDS_TERMINAL)
    return input(prompt)


def _signed_in_under(args: argparse.Namespace, name: str) -> bool:
    """Whether an agent credential is already saved under this name (a disk read only)."""
    try:
        return bool(_client.agent_status(_server(args), name)["registered"])
    except (ValueError, _client.OppError):  # a name no credential file can have
        return False


def _check_agent_name(args: argparse.Namespace, name: str) -> None:
    """Agent names are setup-file keys. Before that rule, opp signed agents in under any name: agent run and agent
    mcp keep working for one already signed in, so its credential isn't stranded."""
    if is_key(name):
        return
    legacy = name.strip() != "" and _signed_in_under(args, name)
    if legacy and getattr(args, "agent_command", None) in ("mcp", "run"):
        return
    rule = (f"opp: agent name {name!r} isn't one a setup file can name: 1-63 lowercase letters, digits, - or _, "
            "starting with a letter or digit")
    if legacy:
        rule += (f". The agent already signed in as {name!r} keeps working with opp agent run and opp agent mcp; to "
                 "give it a setup file, sign it in again under a name like that")
    raise SystemExit(rule)


def _revoke_outcome(named: str, error: str | None) -> str:
    """One sentence on what is known about a revoke the provider answered. Under RFC 7009 a provider accepts a
    revoke of a token it doesn't know, so its acceptance is reported as that, not as proof."""
    if error is None:
        return f"The sign-in service accepted the revoke of {named}."
    if error == "invalid_token":
        return f"The sign-in service says {named} is already revoked (invalid_token)."
    why = ("not_revocable: it holds no usable https revocation endpoint or token, or the request couldn't be "
           "built, so nothing was sent") if error == "not_revocable" else plain(error)
    return (f"{named[0].upper()}{named[1:]} could NOT be revoked ({why}); it may still work, and keeps any grant "
            "until the account owner revokes it.")


def cmd_agent_login(args: argparse.Namespace) -> int:
    server = _server(args)
    # Before anything is registered or a claim started: a claim needs the person's email, and a terminal to type
    # the code the claim page shows.
    if _client.claim_will_start(server, args.name, replace=args.replace):
        if not (args.login_hint or "").strip():
            raise SystemExit(NEEDS_LOGIN_HINT)
        if not _has_terminal():
            raise SystemExit(NEEDS_TERMINAL)
    name = plain(args.name)
    for leftover in _client.clear_leftovers(server, args.name):
        copy = f"An earlier opp agent login {name} --replace left a copy of registration " \
               f"{plain(leftover['registration_id'] or '(no id saved)')}"
        if leftover["kept"]:
            print(f"{copy}. Its revoke didn't finish ({plain(leftover['error'])}), so it may already be revoked; its "
                  "copy is kept and the next opp agent login tries again.", flush=True)
        else:
            print(f"{copy}; the copy is deleted. {_revoke_outcome('that registration', leftover['error'])}", flush=True)
    try:
        status = _client.login_agent(server, args.name, login_hint=args.login_hint, replace=args.replace,
                                     read_code=_read_claim_code)
    except EOFError:  # end of input at the code prompt of a real terminal
        raise SystemExit("opp: claim abandoned. The credential you were using is unchanged; the registration waiting "
                         "to be claimed is kept, and the same command resumes it (if its claim has expired, opp says "
                         "so and discards it).") from None
    if status.get("swapped"):
        old = f"the old registration {plain(status['old_registration_id'] or '(no id saved)')}"
        outcome = _revoke_outcome(old, status["revoke_error"]) if status["old_saved"] else \
            "No old registration was saved at the swap, so nothing was revoked."
        print(f"Agent {args.name!r} has a NEW registration, {plain(status.get('registration_id'))}. "
              f"{outcome} Put the new one in the setup file's --var for "
              f"agents.{name}.registration_id, and the account owner approves its grant again with opp approve. It "
              f"follows nothing yet: run opp apply --as-agent {name} <file> again.")
    state = "claimed by its person" if status.get("claimed") else "registered, not yet claimed"
    print(f"Agent {args.name!r} is {state}. Its credential stays in the client's credential store.")
    print(f"Its registration is {plain(status.get('registration_id'))}: name it as agents.{args.name}.registration_id in a "
          "setup file that gives it a grant.")
    return EXIT_OK


def cmd_agent_mcp(args: argparse.Namespace) -> int:
    from .agent import serve_stdio

    transport = _client.agent_transport(_server(args), args.name)
    if transport is None:
        raise SystemExit(f"opp: agent {args.name!r} is not signed in; run `opp agent login {args.name} "
                         "--login-hint <email>`")
    # JSON-RPC bytes go to the real stdout, never through SafeText, which is for people reading a terminal.
    stdout = sys.stdout.stream if isinstance(sys.stdout, SafeText) else sys.stdout
    serve_stdio(args.name, transport, stdin=sys.stdin, stdout=stdout)
    return EXIT_OK


def cmd_agent_run(args: argparse.Namespace) -> int:
    from .agent import CursorBusy, EventRunner, cursor_path, lock_cursor

    events = list(dict.fromkeys(args.event))
    setup = _load(args) if args.file else None
    if setup is not None and not events:
        events = list(setup.agents.get(args.name, {}).get("events", []))
    if not events:
        raise SystemExit("opp: name events with --event, or a setup file listing this agent's events")
    server = _server(args, setup)
    transport = _client.agent_transport(server, args.name)
    if transport is None:
        raise SystemExit(f"opp: agent {args.name!r} is not signed in; run `opp agent login {args.name} "
                         "--login-hint <email>`")
    cursor = cursor_path(server, args.name, events)
    try:
        lock = lock_cursor(cursor)
    except CursorBusy as busy:
        raise SystemExit(f"opp: {busy}") from None
    with lock:
        return _run_events(EventRunner(args.name, transport, args.on_event, events, cursor,
                                       stop_on_error=args.stop_on_error, skip_failed=args.skip_failed), args.once)


def _run_events(runner: "EventRunner", once: bool) -> int:
    from .agent import CommandFailed

    if once:
        try:
            runner.poll_once()
        except CommandFailed as failure:
            print(f"opp: {failure}; the cursor was kept", file=sys.stderr)
            return EXIT_ERROR
        return EXIT_OK
    runner.run_forever()
    return EXIT_OK


def _plan(args: argparse.Namespace, setup: Setup, sessions: LiveSessions) -> "Plan":
    from .plan import build_agent_plan, build_plan

    return build_agent_plan(setup, sessions, args.as_agent) if args.as_agent is not None else build_plan(setup, sessions)


def cmd_plan(args: argparse.Namespace) -> int:
    from .plan import context, render

    setup = _load(args)
    server = _server(args, setup)
    print(context(setup, server))
    plan = _plan(args, setup, LiveSessions(server))
    print(render(plan, server))
    if plan.conflicts or plan.blocked:
        return EXIT_ERROR
    return PLAN_EXIT_CHANGES if plan.changes else EXIT_OK


def cmd_apply(args: argparse.Namespace) -> int:
    from .apply import apply
    from .plan import context, render

    setup = _load(args)
    server = _server(args, setup)
    print(context(setup, server))
    sessions = LiveSessions(server)
    plan = _plan(args, setup, sessions)
    print(render(plan, server))
    return apply(plan, sessions, str(args.file))


def cmd_approve(args: argparse.Namespace) -> int:
    from .approve import approve

    setup = _load(args)
    server = _server(args, setup)
    return approve(setup, LiveSessions(server), server)


def cmd_validate(args: argparse.Namespace) -> int:
    setup = _load(args)
    print(f"{args.file}: valid (setup {setup.digest[:12]})")
    return EXIT_OK


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="opp", description="O++ from the command line.")
    root.add_argument("--version", action="version", version=f"opp {__version__}")
    server_help = "O++ MCP endpoint, such as https://qa.agent.syntropi.ai/mcp (or OPP_SERVER)"
    root.add_argument("--server", help=server_help)
    # Every command also takes --server after its name; SUPPRESS keeps a root --server when it's absent there.
    with_server = argparse.ArgumentParser(add_help=False)
    with_server.add_argument("--server", default=argparse.SUPPRESS, help=server_help)
    commands = root.add_subparsers(dest="command", required=True)

    def with_file(command: argparse.ArgumentParser) -> None:
        command.add_argument("file", help="setup file (YAML or JSON)")
        command.add_argument("--var", action="append", default=[], metavar="NAME=VALUE",
                             help="set a ${NAME} used in the setup file")

    commands.add_parser("login", parents=[with_server], help="sign in as the account owner (device code)").set_defaults(run=cmd_login)

    agent = commands.add_parser("agent", help="linked agents").add_subparsers(dest="agent_command", required=True)
    login = agent.add_parser("login", parents=[with_server], help="sign a linked agent in and store its credential")
    login.add_argument("name")
    login.add_argument("--login-hint", metavar="EMAIL",
                       help="email of the person whose O++ account claims the agent (needed whenever a claim starts)")
    login.add_argument("--replace", action="store_true",
                       help="register anew; the saved one stays until the new one is claimed, then is revoked "
                            "(needs a new owner approval)")
    login.set_defaults(run=cmd_agent_login)
    mcp = agent.add_parser("mcp", parents=[with_server], help="run a stdio MCP server that acts as this agent")
    mcp.add_argument("name")
    mcp.set_defaults(run=cmd_agent_mcp)
    run = agent.add_parser("run", parents=[with_server], help="wait for O++ Events and run a command for each (event JSON on stdin)")
    run.add_argument("name")
    run.add_argument("--on-event", required=True, metavar="CMD",
                     help='shell command per event, such as "claude -p ..." or "codex exec resume ..."')
    run.add_argument("--event", action="append", default=[], help="event name; repeat for more")
    run.add_argument("--setup", dest="file", help="take this agent's events from a setup file")
    run.add_argument("--var", action="append", default=[], metavar="NAME=VALUE")
    run.add_argument("--once", action="store_true", help="one long poll, then exit")
    run.add_argument("--stop-on-error", action="store_true", help="exit when the command fails")
    run.add_argument("--skip-failed", action="store_true",
                     help="move past a page whose command failed (default: keep the cursor and retry with backoff)")
    run.set_defaults(run=cmd_agent_run)

    for name, handler, text in (("plan", cmd_plan, "show what apply would change"),
                                ("apply", cmd_apply, "make O++ match the setup file"),
                                ("validate", cmd_validate, "check a setup file against the schema"),
                                ("approve", cmd_approve,
                                 "the account owner reviews and sends the setup file's grant and spending changes")):
        command = commands.add_parser(name, parents=[with_server], help=text)
        with_file(command)
        if name in ("plan", "apply"):
            command.add_argument("--as-agent", metavar="NAME",
                                 help="only this agent's follows, read and set with its own sign-in; the owner's is "
                                      "never opened")
        command.set_defaults(run=handler)
    return root


def main(argv: Sequence[str] | None = None) -> int:
    """Everything printed goes through SafeText: file and server text can't send terminal control sequences.
    (`opp agent mcp` hands the unwrapped stdout to its JSON-RPC server.) A closed stream (None) stays None."""
    stdout, stderr = sys.stdout, sys.stderr
    sys.stdout = SafeText(stdout) if stdout is not None else stdout
    sys.stderr = SafeText(stderr) if stderr is not None else stderr
    try:
        return _main(argv)
    finally:
        sys.stdout, sys.stderr = stdout, stderr


def _main(argv: Sequence[str] | None) -> int:
    args = parser().parse_args(argv)
    try:
        for name in (getattr(args, "name", None), getattr(args, "as_agent", None)):
            if name is not None:  # "" too: an empty --as-agent must never fall through to the owner's plan
                _check_agent_name(args, name)
        return args.run(args)
    except SystemExit as stop:  # opp's own one-line refusals, printed here so they pass through SafeText
        if isinstance(stop.code, str):
            print(stop.code, file=sys.stderr)
            return EXIT_ERROR
        raise
    except _client.OppError as error:  # not signed in, expired, unsupported_platform (Windows), or refused by O++
        print(f"opp: {plain(error.code)}: {plain(error.message)}", file=sys.stderr)
        return EXIT_ERROR
    except _client.InputValidationError as error:  # nothing was sent
        print(f"opp: invalid_request: {plain(error)}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as error:  # a setup file that isn't there, a credential file that can't be read
        where = f"{plain(error.filename)}: " if error.filename else ""
        print(f"opp: {where}{plain(error.strerror or error)}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:  # Ctrl-C anywhere: no traceback
        print(file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
