"""Execute a plan's changes in dependency order, except owner approvals: only `opp approve` sends those."""

from __future__ import annotations

import sys
from typing import Any, TextIO

from ._client import OppToolError
from .display import plain
from .plan import Action, Plan, Sessions

EXIT_OK, EXIT_ERROR, EXIT_APPROVALS_PENDING = 0, 1, 3
SETUP_DELETED = "agent_setup_deleted"
MAX_RECREATE_GENERATIONS = 20  # each one a setup deleted after being created from this same file


def _send_recreating(tools: Any, action: Action, arguments: dict[str, Any], plan: Plan) -> dict[str, Any]:
    """Send the action. O++ binds a create's key to the setup it made, even once deleted, so a create refused with
    agent_setup_deleted goes again with generation 1, 2, ...: every apply of this file walks the same keys."""
    assert action.tool is not None
    generation = 0
    while True:
        try:
            return getattr(tools, action.tool)(**arguments)
        except OppToolError as error:
            generation += 1
            if (error.code != SETUP_DELETED or action.rebuild_after_delete is None
                    or generation > MAX_RECREATE_GENERATIONS):
                raise
            arguments = action.rebuild_after_delete(plan.ids, generation)


def apply(plan: Plan, sessions: Sessions, setup_path: str, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    if plan.conflicts:
        for action in plan.conflicts:
            print(f"x {action.summary}", file=out)
        print("apply stopped before any write: fix the conflicts above.", file=out)
        return EXIT_ERROR

    changed = 0
    for action in plan.ordered():
        # The plan is the one owner of "owner-only": its approve actions are never sent here.
        if action.op == "approve" or action.tool is None or action.build is None:
            continue
        arguments = action.build(plan.ids)
        tools = sessions.owner() if action.actor == "owner" else sessions.agent(action.actor)
        if tools is None:
            raise AssertionError(f"plan built {action.key} for agent {action.actor!r}, which has no sign-in")
        try:
            result = _send_recreating(tools, action, arguments, plan)
        except OppToolError as error:
            hint = " Run apply signed in as the account owner (opp login)." if error.code == "person_required" else ""
            print(f"x {action.summary}: {plain(error.code)}: {plain(error.message)}.{hint}", file=out)
            if error.code == SETUP_DELETED and action.rebuild_after_delete is not None:
                print(f"apply stopped after {changed} change(s): this file's {MAX_RECREATE_GENERATIONS + 1} create keys "
                      "for that setup are used up (each made a setup that was then deleted). Rename the setup or change "
                      "its settings to get new keys.", file=out)
                return EXIT_ERROR
            print(f"apply stopped after {changed} change(s); run it again to continue.", file=out)
            return EXIT_ERROR
        if action.record is not None:
            action.record(plan.ids, result)
        if result.get("created", True) is False and action.op == "ensure":
            continue  # the server confirmed nothing changed
        changed += 1
        print(f"  done: {action.summary}", file=out)

    print("No changes." if changed == 0 else f"{changed} change(s) applied.", file=out)
    for action in plan.blocked:
        print(f"- not resolved: {action.summary}", file=out)
    if plan.approvals:
        print(f"{len(plan.approvals)} grant or spending change(s) were NOT sent:", file=out)
        for action in plan.approvals:
            print(f"  ! {action.summary}", file=out)
        print(f"The account owner reviews and sends them from their own terminal: opp approve {setup_path}", file=out)
    if plan.blocked:
        return EXIT_ERROR
    return EXIT_APPROVALS_PENDING if plan.approvals else EXIT_OK
