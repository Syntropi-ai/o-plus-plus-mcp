"""Load, substitute and validate a setup file.

`${NAME}` and `${NAME:-default}` are filled only from the values the person
running opp passes with --var, never from the environment: an agent may write
the file, and the environment of the owner who runs it can hold secrets.
`$${` writes a literal `${`.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import jsonschema
import yaml

from .display import plain

SCHEMA_RESOURCE = "opp-setup.schema.json"  # package data of opp_cli
_VAR = re.compile(r"\$(\$)?\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class SetupError(Exception):
    pass


@dataclass(frozen=True)
class Setup:
    data: dict[str, Any]
    digest: str  # sha256 of the substituted, canonical setup; seeds idempotency keys
    # Each name filled from --var, with the file paths it landed in; every command lists them.
    variables: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def spaces(self) -> dict[str, dict[str, Any]]:
        return self.data.get("spaces", {})

    @property
    def agents(self) -> dict[str, dict[str, Any]]:
        return self.data.get("agents", {})

    @property
    def hosted_agents(self) -> dict[str, dict[str, Any]]:
        return self.data.get("hosted_agents", {})


NAME_SHOWN = 40  # characters of a free-text key (a hosted setup name) shown in a path


def _join(path: str, key: Any) -> str:
    """A file path for display: plain keys as .key, anything else (a hosted setup name) quoted as ['...']."""
    if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return f"{path}.{key}" if path else key
    shown = str(key) if len(str(key)) <= NAME_SHOWN else str(key)[:NAME_SHOWN] + "…"
    return f"{path}[{shown!r}]"


def _join_surrogates(value: Any) -> Any:
    """PyYAML decodes a JSON-style \\ud83d\\ude80 as two lone surrogates; join each pair into its character."""
    if isinstance(value, str):
        joined = value.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
        if any("\ud800" <= c <= "\udfff" for c in joined):
            raise SetupError(f"{plain(joined[:40])}: a lone surrogate escape isn't a character; write the character "
                             "itself or a complete pair")
        return joined
    if isinstance(value, list):
        return [_join_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {_join_surrogates(key): _join_surrogates(item) for key, item in value.items()}
    return value


def _substitute(value: Any, variables: Mapping[str, str], used: dict[str, list[str]], path: str = "") -> Any:
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            escaped, name, default = match.group(1), match.group(2), match.group(3)
            if escaped:
                return match.group(0)[1:]
            if name in variables:
                used.setdefault(name, []).append(path or "(root)")
                return variables[name]
            if default is not None:
                return default
            raise SetupError(f"${{{name}}} has no value; pass --var {name}=... (opp never reads it from the environment)")
        return _VAR.sub(replace, value)
    if isinstance(value, list):
        return [_substitute(item, variables, used, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, dict):
        return {key: _substitute(item, variables, used, _join(path, key)) for key, item in value.items()}
    return value


# JavaScript's String.prototype.trim set: O++ trims these from names, titles and rate cards before storing them.
JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
                "\u2028\u2029\u202f\u205f\u3000\ufeff"


def js_trim(text: str) -> str:
    return text.strip(JS_WHITESPACE)


def _trim_free_text(data: dict[str, Any]) -> None:
    """Trim what O++ trims before storing it, so a YAML block scalar's trailing newline never reads as a change."""
    def entries(container: Any) -> list[dict[str, Any]]:  # anything else is left for the schema check to name
        return [entry for entry in container.values() if isinstance(entry, dict)] if isinstance(container, dict) else []

    for space in entries(data.get("spaces")):
        if isinstance(space.get("purpose"), str):
            space["purpose"] = js_trim(space["purpose"])
        for channel in entries(space.get("channels")):
            if isinstance(channel.get("purpose"), str):
                channel["purpose"] = js_trim(channel["purpose"])
    for hosted in entries(data.get("hosted_agents")):
        if isinstance(hosted.get("request"), str):
            hosted["request"] = js_trim(hosted["request"])


def schema() -> dict[str, Any]:
    return json.loads(importlib.resources.files("opp_cli").joinpath(SCHEMA_RESOURCE).read_text(encoding="utf-8"))


def is_key(text: str) -> bool:
    """A setup-file key, as the schema defines it: what a linked agent's name must be to be named in a file."""
    return jsonschema.Draft202012Validator(schema()["$defs"]["key"]).is_valid(text)


def _check_references(data: dict[str, Any]) -> None:
    spaces = data.get("spaces", {})

    def space_key(key: str, where: str) -> None:
        if key not in spaces:
            raise SetupError(f"{where}: unknown space {key!r}")

    for name, agent in data.get("agents", {}).items():
        for target in agent.get("follows", []):
            space_key(target["space"], f"agents.{name}.follows")
            channel = target.get("channel")
            if channel and channel != "general" and channel not in spaces[target["space"]].get("channels", {}):
                raise SetupError(f"agents.{name}.follows: unknown channel {channel!r} in space {target['space']!r}")
    for name, hosted in data.get("hosted_agents", {}).items():
        for field in ("read_spaces", "write_spaces", "post_spaces"):
            for key in hosted.get(field, []):
                space_key(key, f"{_join('hosted_agents', name)}.{field}")
        if "destination_space" in hosted:
            space_key(hosted["destination_space"], f"{_join('hosted_agents', name)}.destination_space")
    padded = [f"spaces.{key}.title" for key, space in spaces.items() if js_trim(space["title"]) != space["title"]]
    padded += [f"spaces.{key}.channels.{ckey}.title" for key, space in spaces.items()
               for ckey, channel in space.get("channels", {}).items() if js_trim(channel["title"]) != channel["title"]]
    padded += [_join("hosted_agents", name) for name in data.get("hosted_agents", {}) if js_trim(name) != name]
    padded += [f"{_join('hosted_agents', name)}.continuation.accepted_rate_card" for name, hosted in data.get("hosted_agents", {}).items()
               if js_trim(str(hosted.get("continuation", {}).get("accepted_rate_card", ""))) !=
               str(hosted.get("continuation", {}).get("accepted_rate_card", ""))]
    if padded:
        raise SetupError(f"{', '.join(padded)}: O++ trims leading and trailing spaces, so this would never match; "
                         "remove them")
    for name, hosted in data.get("hosted_agents", {}).items():
        _check_hosted_is_expressible(name, hosted)
    titles = [space["title"] for space in spaces.values()]
    if len(titles) != len(set(titles)):
        raise SetupError("two spaces share a title; titles identify Spaces on the server")
    for key, space in spaces.items():
        channel_titles = [channel["title"] for channel in space.get("channels", {}).values()]
        if len(channel_titles) != len(set(channel_titles)):
            raise SetupError(f"spaces.{key}: two channels share a title")


def _check_hosted_is_expressible(name: str, hosted: dict[str, Any]) -> None:
    """Refuse a hosted setup that needs consent to disclose one Space's content in another, which a setup file can't
    hold: every apply would send an update O++ refuses. O++'s rule: every read Space x write/post Space pair whose
    Spaces differ needs consent, so none is needed when the setup writes and posts nowhere, or reads exactly one Space
    and writes and posts only there. (Curator, which needs a curation mode, is outside the schema.)"""
    reads = set(hosted["read_spaces"])
    for destination in [*hosted.get("write_spaces", []), *hosted.get("post_spaces", [])]:
        if reads - {destination}:
            raise SetupError(f"{_join('hosted_agents', name)}: writing or posting in {destination!r} while reading "
                             f"{sorted(reads - {destination})!r} needs cross-Space disclosure consent a setup file "
                             f"can't express; set it up with agent_configure over your own MCP sign-in, "
                             f"with cross_space_disclosure")


def parse(text: str, variables: Mapping[str, str] | None = None) -> Setup:
    """variables are the --var values only; nothing comes from the environment."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise SetupError(f"not valid YAML: {error}") from error
    if not isinstance(raw, dict):
        raise SetupError("a setup file is a YAML or JSON object")
    used: dict[str, list[str]] = {}
    # Joined before substituting, so From --var paths show a hosted name as the plan does; and after, for --var values.
    data = _join_surrogates(_substitute(_join_surrogates(raw), variables or {}, used))
    _trim_free_text(data)
    errors = sorted(jsonschema.Draft202012Validator(schema()).iter_errors(data), key=lambda e: list(e.path))
    if errors:
        lines = [f"  {plain('/'.join(str(p) for p in error.path)) or '(root)'}: {plain(error.message[:300])}"
                 for error in errors]
        raise SetupError("setup file does not match the schema:\n" + "\n".join(lines))
    _check_references(data)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return Setup(data=data, digest=hashlib.sha256(canonical.encode("utf-8")).hexdigest(), variables={name: tuple(paths) for name, paths in sorted(used.items())})


def load(path: str | Path, variables: Mapping[str, str] | None = None) -> Setup:
    return parse(Path(path).read_text(encoding="utf-8"), variables)
