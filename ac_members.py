"""Pure member configuration helpers; filesystem discovery belongs to the caller.

Configuration extension fields are retained. Registry-owned defaults live in
``member_provenance[name] = {source: "registry", defaults: {...}}``. A
``custom_fields`` list pins observed or explicitly edited overrides, including
deletions and edits whose value happens to equal a default. Members without
this provenance are legacy/user-owned and are never adopted implicitly.

Disabled members retain their definition with ``enabled: false``. Removal
leaves the name in the top-level ``removed_members`` list so scanning cannot
recreate it. No function reads personal files, credentials, or runtime state.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable, Iterable, Optional


_DEFAULT_FIELDS = frozenset(("kind", "cmd", "label", "short", "login"))
_EDIT_FIELDS = frozenset(("label", "account_label", "login", "tags"))
_MISSING = object()


def _metadata(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    provenance = config.get("member_provenance", {})
    removed = config.get("removed_members", [])
    if not isinstance(provenance, dict):
        raise ValueError("member_provenance must be an object")
    if not isinstance(removed, list) or not all(isinstance(name, str) for name in removed):
        raise ValueError("removed_members must be a list of member names")
    return provenance, removed


def _import_record(provenance: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
    record = provenance.get(name)
    if record is None:
        return None
    if not isinstance(record, dict):
        raise ValueError("member provenance for %s must be an object" % name)
    if record.get("source") != "registry":
        return None
    if not isinstance(record.get("defaults"), dict):
        raise ValueError("registry provenance for %s requires defaults" % name)
    custom = record.get("custom_fields", [])
    if not isinstance(custom, list) or not all(isinstance(field, str) for field in custom):
        raise ValueError("custom_fields for %s must be a list of field names" % name)
    return record


def merge_discovered(
    config: dict[str, Any],
    registry: Iterable[dict[str, Any]],
    discover: Callable[[dict[str, Any]], Optional[list[str]]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return a deep-copied configuration and effective member changes.

    ``discover(spec)`` receives a deep copy of a validated registry spec. It
    returns the complete argv to persist (executable/path pattern AND registry
    arguments), or ``None`` when unavailable. This function does not append
    ``args``, resolve paths, test executables, or call a provider. Discovery is
    skipped for tombstoned names. Exceptions propagate without mutating inputs.

    Only kind/cmd/label/short/login are importable defaults. For tracked members,
    a field is refreshed, added, or removed only if its current value/presence
    still equals its recorded imported default and it is not pinned custom.
    Any observed difference pins that field, even if the new upstream value
    now equals the user's value. Legacy members remain entirely unchanged.

    ``changes`` is ordered by registry order: each item is
    ``{"name": str, "action": "added"|"updated", "fields": [str, ...]}``.
    Fields are sorted, describe effective changes (including removals), and
    exclude provenance-only updates. Save the returned config even when this
    list is empty. A cmd/kind refresh clears that member's stale test cache.
    """
    result = deepcopy(config)
    provenance, removed = _metadata(result)
    changes: list[dict[str, Any]] = []
    for spec in registry:
        name = spec["id"]
        if name in removed:
            continue
        command = discover(deepcopy(spec))
        if command is None:
            continue
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
            raise ValueError("discover(%s) must return a nonempty argv list or None" % name)
        defaults = {
            "kind": spec["kind"], "cmd": deepcopy(command),
            "label": spec["name"], "short": spec["short"],
        }
        if spec.get("login"):
            defaults["login"] = deepcopy(spec["login"])
        if name not in result["members"]:
            result["members"][name] = defaults
            result.setdefault("member_provenance", provenance)[name] = {
                "source": "registry", "defaults": deepcopy(defaults),
            }
            result["tested"].pop(name, None)
            changes.append({"name": name, "action": "added", "fields": sorted(defaults)})
            continue
        record = _import_record(provenance, name)
        if record is None:
            continue
        member = result["members"][name]
        baseline = record["defaults"]
        custom = set(record.get("custom_fields", []))
        fields = []
        for field in sorted(_DEFAULT_FIELDS):
            current = member.get(field, _MISSING)
            previous = baseline.get(field, _MISSING)
            if field in custom:
                continue
            if current != previous:
                custom.add(field)
                continue
            incoming = defaults.get(field, _MISSING)
            if current == incoming:
                continue
            if incoming is _MISSING:
                member.pop(field, None)
                baseline.pop(field, None)
            else:
                member[field] = deepcopy(incoming)
                baseline[field] = deepcopy(incoming)
            fields.append(field)
        if custom:
            record["custom_fields"] = sorted(custom)
        if fields:
            if "cmd" in fields or "kind" in fields:
                result["tested"].pop(name, None)
            changes.append({"name": name, "action": "updated", "fields": fields})
    return result, changes


def member_order(config: dict[str, Any], scene: dict[str, Any]) -> list[str]:
    """Return enabled candidates, applying ``first`` inside the ``order`` allowlist.

    An absent order uses scene.prefer followed by configuration insertion order;
    an explicit empty order permits nobody. Unknown/removed/disabled names and
    duplicates are omitted. Legacy order lists remain explicit allowlists.
    ``first`` never adds a name outside the allowlist. Health tests and runtime
    pauses are deliberately left to the caller, so they never freeze priority.
    """
    _, removed = _metadata(config)
    members = config["members"]
    override = config["scenes"].get(scene["id"], {})
    candidates = override["order"] if "order" in override else list(scene.get("prefer", [])) + list(members)
    names = []
    for name in candidates:
        if name in members and name not in removed and members[name].get("enabled", True) is not False and name not in names:
            names.append(name)
    first = override.get("first")
    if first in names:
        names.remove(first)
        names.insert(0, first)
    return names


def manage_member(
    config: dict[str, Any], action: str, name: Optional[str] = None,
    values: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Return a detached configuration for list/enable/disable/remove/edit.

    ``list`` requires no name/values and returns the complete config snapshot,
    retaining disabled definitions and removal tombstones for caller formatting.
    Other actions require an existing member. ``edit`` takes a nonempty mapping
    containing only label/account_label (strings) and login/tags (string lists).
    ``None`` deletes a field; an empty list explicitly stores no login/tags.
    Explicit edits pin imported fields even when they equal a default.

    Removal drops the definition, test cache, provenance, and known routing
    references (first/order/fallback/set), while preserving empty allowlists,
    unknown extensions, and history. It never deletes files or credentials.
    Errors raise ValueError, and inputs remain unchanged on every path.
    """
    if action not in ("list", "enable", "disable", "remove", "edit"):
        raise ValueError("unknown member action: %s" % action)
    if action != "edit" and values is not None:
        raise ValueError("only member edit accepts values")
    if action == "list":
        if name is not None:
            raise ValueError("member list does not accept a member name")
        return deepcopy(config)
    if not isinstance(name, str) or name not in config["members"]:
        raise ValueError("unknown member: %s" % name)
    if action == "edit":
        if not isinstance(values, dict) or not values:
            raise ValueError("member edit requires at least one field")
        for field, value in values.items():
            if field not in _EDIT_FIELDS:
                raise ValueError("member edit cannot change field: %s" % field)
            if value is None:
                continue
            if field in ("label", "account_label"):
                valid = isinstance(value, str)
            else:
                valid = isinstance(value, list) and all(isinstance(item, str) and item for item in value)
            if not valid:
                raise ValueError("invalid member edit value for %s" % field)
    result = deepcopy(config)
    provenance, removed = _metadata(result)
    member = result["members"][name]
    if action in ("enable", "disable"):
        member["enabled"] = action == "enable"
    elif action == "remove":
        del result["members"][name]
        result["tested"].pop(name, None)
        provenance.pop(name, None)
        if name not in removed:
            result.setdefault("removed_members", removed).append(name)
        for override in result["scenes"].values():
            if override.get("first") == name:
                override.pop("first")
            for field in ("order", "fallback"):
                if field in override:
                    override[field] = [candidate for candidate in override[field] if candidate != name]
            if isinstance(override.get("set"), dict):
                override["set"].pop(name, None)
    else:
        record = _import_record(provenance, name)
        for field, value in values.items():
            if value is None:
                member.pop(field, None)
            else:
                member[field] = deepcopy(value)
        if record is not None:
            record["custom_fields"] = sorted(set(record.get("custom_fields", [])) | set(values))
    return result
