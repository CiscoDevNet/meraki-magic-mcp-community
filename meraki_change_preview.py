# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: MIT

"""Compare a proposed Meraki change with the current settings, without changing anything."""

import inspect
import re
from typing import Any, Callable, Mapping, NamedTuple

###################
# CURRENT SETTINGS
###################

_CHANGE = re.compile(r"(update|delete|remove)(\w+)")
_ID_PARAMETER = re.compile(r"(?:\w+I|i)d")


class CurrentSettings(NamedTuple):
    """How to read what a method changes."""

    read_method: str
    parameters: dict[str, Any]
    entry_id: tuple[str, Any] | None  # the parameter that picks one entry of the list that is read


def _required(method: Callable) -> list[str]:
    return [
        name for name, parameter in inspect.signature(method).parameters.items()
        if name != "self"
        and parameter.default is parameter.empty
        and parameter.kind is not parameter.VAR_KEYWORD
        and parameter.kind is not parameter.VAR_POSITIONAL
    ]


def find_current_settings(section: Any, method_name: str, params: Mapping[str, Any]) -> CurrentSettings | None:
    """Find the read method for what an update or delete method changes, or None if there is none.

    updateNetwork is read with getNetwork. Where Meraki can only list, as for
    updateOrganizationAdmin, it is one entry of getOrganizationAdmins.
    """
    match = _CHANGE.fullmatch(method_name)
    if not match:
        return None
    subject = match.group(2)
    names = ["get" + subject, f"get{subject}s", "get" + re.sub("y$", "ies", subject)]
    for name in names:
        read = getattr(section, name, None)
        if read is None:
            continue
        needed = _required(read)
        if not set(needed) <= set(params):
            continue
        parameters = {key: params[key] for key in needed}
        if "total_pages" in inspect.signature(read).parameters:
            parameters["total_pages"] = "all"
        if name == names[0]:
            return CurrentSettings(name, parameters, None)
        ids = [
            key for key in _required(getattr(section, method_name))
            if key not in needed and key in params and _ID_PARAMETER.fullmatch(key)
        ]
        if len(ids) == 1:
            return CurrentSettings(name, parameters, (ids[0], params[ids[0]]))
    return None


def find_entry(data: Any, entry_id: tuple[str, Any]) -> Any:
    """Return the entry of a list response with this ID, or None."""
    entries = data.get("items") if isinstance(data, Mapping) else data
    name, wanted = entry_id
    for key in (name, "id"):
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping) and key in entry and str(entry[key]) == str(wanted):
                return entry
    return None


###################
# COMPARISON
###################


def _same(current: Any, proposed: Any) -> bool:
    """Compare values the way Meraki does: 10 equals "10", and "any" equals "Any"."""
    if isinstance(current, Mapping) and isinstance(proposed, Mapping):
        return current.keys() == proposed.keys() and all(_same(current[key], proposed[key]) for key in current)
    if isinstance(current, list) and isinstance(proposed, list):
        return len(current) == len(proposed) and all(map(_same, current, proposed))
    if current == proposed and isinstance(current, bool) == isinstance(proposed, bool):
        return True
    if any(isinstance(value, (bool, list, Mapping, type(None))) for value in (current, proposed)):
        return False
    return str(current) == str(proposed) or str(current).lower() == str(proposed).lower() == "any"


def _covers(current: Any, proposed: Any) -> bool:
    """Whether the proposed entry equals the current one apart from settings it leaves out."""
    if isinstance(current, Mapping) and isinstance(proposed, Mapping):
        return bool(proposed) and all(key in current and _same(current[key], proposed[key]) for key in proposed)
    return _same(current, proposed)


def _is_default_rule(entry: Any) -> bool:
    """Meraki lists this firewall rule but always adds it itself, so updates leave it out."""
    return isinstance(entry, Mapping) and entry.get("comment") == "Default rule"


def _compare_lists(current: list, proposed: list) -> dict[str, Any] | None:
    """Compare two lists as a whole, because Meraki replaces a list with the one it is sent."""
    if not any(_is_default_rule(entry) for entry in proposed):
        current = [entry for entry in current if not _is_default_rule(entry)]
    remaining = dict(enumerate(current))
    matches: dict[int, int] = {}
    # Exact matches first, so that an entry with fewer settings cannot take the place of another
    for matching in (_same, _covers):
        for position, entry in enumerate(proposed):
            if position not in matches:
                found = next((index for index, old in remaining.items() if matching(old, entry)), None)
                if found is not None:
                    matches[position] = found
                    del remaining[found]
    left_out = sorted({
        key for position, index in matches.items() if isinstance(current[index], Mapping)
        for key in current[index].keys() - proposed[position].keys()
    })
    order = [matches[position] for position in sorted(matches)]
    difference: dict[str, Any] = {}
    if remaining:
        difference["removed"] = list(remaining.values())
    added = [entry for position, entry in enumerate(proposed) if position not in matches]
    if added:
        difference["added"] = added
    if order != sorted(order):
        difference["reordered"] = True
    if left_out:
        difference["settings_left_out_of_kept_entries"] = left_out
    if difference:
        difference["kept_entries"] = len(matches)
    return difference or None


def compare_settings(current: Mapping[str, Any], proposed: Mapping[str, Any]) -> dict[str, Any]:
    """Describe what sending the proposed settings would change."""
    changes: dict[str, Any] = {}
    unchanged: list[str] = []
    unknown: dict[str, Any] = {}
    left_out: list[str] = []

    def compare(old: Mapping[str, Any], new: Mapping[str, Any], prefix: str) -> None:
        for key, value in new.items():
            name = prefix + key
            if key not in old:
                unknown[name] = value
            elif isinstance(value, Mapping) and isinstance(old[key], Mapping) and value:
                left_out.extend(f"{name}.{inner}" for inner in old[key] if inner not in value)
                compare(old[key], value, f"{name}.")
            elif isinstance(value, list) and isinstance(old[key], list):
                difference = _compare_lists(old[key], value)
                if difference:
                    changes[name] = difference
                else:
                    unchanged.append(name)
            elif _same(old[key], value):
                unchanged.append(name)
            else:
                changes[name] = {"current": old[key], "proposed": value}

    compare(current, proposed, "")
    result: dict[str, Any] = {"changes": changes}
    if unchanged:
        result["already_set"] = unchanged
    if unknown:
        result["current_value_unknown"] = unknown
    if left_out:
        result["nested_settings_left_out"] = left_out
    return result


def preview_change(section: Any, method_name: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Read the current settings and compare them with a change. Only calls get methods of the section."""
    preview: dict[str, Any] = {"preview_only": "Nothing has been changed", "method": method_name}
    source = find_current_settings(section, method_name, params)
    if source is None:
        reason = (
            "This creates something new, so there are no current settings to compare"
            if method_name.startswith("create")
            else "Meraki has no matching method to read the current settings"
        )
        return {
            **preview,
            "comparison_available": False,
            "reason": reason,
            "proposed": dict(params),
            "hint": "Tell the user that you could not compare this with the current settings, and what will be sent",
        }

    current = getattr(section, source.read_method)(**source.parameters)
    target = {key: value for key, value in params.items() if key in source.parameters}
    if source.entry_id:
        current = find_entry(current, source.entry_id)
        target[source.entry_id[0]] = source.entry_id[1]
        if current is None:
            return {
                "error": "The target of this change was not found",
                "target": target,
                "hint": f"Nothing has been changed. Use {source.read_method} to find the right ID",
            }
    preview.update({"comparison_available": True, "target": target, "current_settings_from": source.read_method})

    if not method_name.startswith("update"):
        return {**preview, "will_be_deleted": current, "hint": "Show the user what will be deleted and ask for approval"}

    proposed = {key: value for key, value in params.items() if key not in target}
    if isinstance(current, list):
        # The response is the list itself, while the update names it
        lists = [key for key, value in proposed.items() if isinstance(value, list)]
        current = {lists[0]: current} if len(lists) == 1 else {}
    result = compare_settings(current if isinstance(current, Mapping) else {}, proposed)
    preview.update(result)
    notes = ["Show the user the current and proposed values and ask for approval before making the change"]
    if any("removed" in change for change in result["changes"].values()):
        notes.append("Meraki replaces the whole list, so entries under removed will be lost")
    if "nested_settings_left_out" in result or any(
        "settings_left_out_of_kept_entries" in change for change in result["changes"].values()
    ):
        notes.append("Meraki may reset settings that are left out; include them to be sure they stay")
    if "current_value_unknown" in result:
        notes.append("Meraki did not return a current value for the settings under current_value_unknown")
    if not result["changes"] and "current_value_unknown" not in result:
        notes = ["These settings already have the proposed values, so there is nothing to change"]
        if "nested_settings_left_out" in result:
            notes.append("Sending them could still reset the settings that are left out")
    return {**preview, "hint": ". ".join(notes)}
