# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: MIT

"""Look up the parameters of Meraki SDK methods and find methods from everyday phrases."""

import difflib
import inspect
import math
import re
from typing import Any, Callable, Iterable, Mapping

###################
# METHOD PARAMETERS
###################

_DOC_PARAMETER = re.compile(r"^\s*- (\w+) \(", re.M)


def accepted_parameters(method: Callable) -> list[str] | None:
    """Return the parameter names an SDK method accepts, or None when they cannot be determined.

    SDK methods take optional parameters through **kwargs and silently drop the ones they
    do not know. Their docstrings list every parameter; a test checks that against the SDK.
    """
    named, takes_kwargs = [], False
    for name, parameter in inspect.signature(method).parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            takes_kwargs = True
        elif parameter.kind is not inspect.Parameter.VAR_POSITIONAL and name != "self":
            named.append(name)
    if not takes_kwargs:
        return named
    documented = _DOC_PARAMETER.findall(inspect.getdoc(method) or "")
    if not documented:
        return None
    return list(dict.fromkeys(named + documented))


def unknown_parameters_error(method_name: str, method: Callable, params: Mapping[str, Any]) -> dict | None:
    """Return an error naming the parameters the SDK would silently drop, or None if there are none."""
    accepted = accepted_parameters(method)
    if accepted is None:
        return None
    unknown = [name for name in params if name not in accepted]
    if not unknown:
        return None
    by_lowercase = {name.lower(): name for name in accepted}
    suggestions = {}
    for name in unknown:
        close = difflib.get_close_matches(name.replace("_", "").lower(), by_lowercase, n=1, cutoff=0.6)
        if close:
            suggestions[name] = by_lowercase[close[0]]
    error = {
        "error": "Unknown parameters",
        "method": method_name,
        "unknown_parameters": unknown,
        "accepted_parameters": accepted,
        "hint": "Nothing was sent to Meraki. Correct or remove the unknown parameters and call again",
    }
    if suggestions:
        error["did_you_mean"] = suggestions
    return error


# Methods that cannot work because the SDK documents these parameters but never sends them.
# A test compares this with the installed SDK, so that it is updated when the SDK is fixed.
UNSENT_PARAMETERS = {
    "deleteOrganizationWirelessSsidsProfilesAssignments": ("ssid", "network"),
}


def unsent_parameters_error(method_name: str) -> dict | None:
    """Return an error for a method whose parameters the SDK leaves out of the request."""
    if method_name not in UNSENT_PARAMETERS:
        return None
    return {
        "error": "Not supported by the installed Meraki SDK",
        "method": method_name,
        "unsent_parameters": list(UNSENT_PARAMETERS[method_name]),
        "hint": (
            "Nothing was sent to Meraki. The SDK leaves these parameters out of the request, so Meraki would not "
            "know what to change. Make this change in the Meraki dashboard instead"
        ),
    }


###################
# METHOD SEARCH
###################

# Phrases that mean something else than their separate words.
_PHRASES = {
    "access points?": "ap",
    "changed|edited|modified": "configuration change",  # asks what happened, not to change something
    "high availability": "failover",
    "spanning tree": "stp",
    "turn off": "disable",
    "turn on": "enable",
    "wi[- ]fi": "wifi",
}

# Words that carry no meaning in a request such as "show me all the clients on my network".
_STOPWORDS = frozenset(
    "a an all and any are at be by can do does find for from get give have how i in is it list look me my of on "
    "or our please see show that the their there this to view want what when where which who with you".split()
)

# Everyday words and the words the Meraki API uses for them. A word always matches itself too.
_SYNONYMS = {
    "wifi": "wireless ssid",
    "wlan": "wireless ssid",
    "password": "psk passphrase",
    "passkey": "psk passphrase",
    "ap": "wireless device",
    "router": "appliance",
    "mx": "appliance",
    "ms": "switch",
    "mr": "wireless",
    "mv": "camera",
    "mt": "sensor",
    "mg": "cellular",
    "change": "update",
    "edit": "update",
    "modify": "update",
    "rename": "update",
    "configure": "update",
    "enable": "update",
    "disable": "update",
    "add": "create claim",
    "new": "create",
    "make": "create",
    "delete": "remove",
    "remove": "delete",
    "restart": "reboot",
    "reset": "reboot cycle",
    "block": "filtering firewall blocked",
    "allow": "filtering firewall allowed",
    "website": "filtering url",
    "site": "network filtering",
    "web": "filtering url",
    "connected": "client",
    "user": "client admin",
    "who": "client",
    "offline": "status availability",
    "online": "status availability",
    "down": "status availability",
    "up": "status availability",
    "health": "status",
    "state": "status",
    "internet": "uplink",
    "wan": "uplink",
    "isp": "uplink",
    "address": "ip",
    "bandwidth": "usage traffic",
    "speed": "throughput bandwidth usage",
    "slow": "latency performance loss",
    "latency": "loss",
    "log": "event",
    "history": "change",
    "administrator": "admin",
    "upgrade": "firmware",
    "version": "firmware",
    "picture": "snapshot",
    "image": "snapshot",
    "photo": "snapshot",
    "footage": "video",
    "temperature": "sensor reading",
    "humidity": "sensor reading",
    "quarantine": "policy",
    "rogue": "marshal",
    "uptime": "boot availability",
    "lease": "dhcp subnet",
    "failover": "spare redundancy",
    "ha": "spare redundancy",
    "battery": "sensor reading",
    "level": "reading",
    "measurement": "reading",
    "people": "analytics",
    "expire": "license",
    "expiration": "license",
    "attack": "security intrusion",
    "threat": "security malware",
    "malware": "security malware",
    "neighbor": "lldp",
    "topology": "lldp",
    "phone": "voice sm",
    "laptop": "sm client",
    "guest": "splash",
    "portal": "splash",
    "error": "status",
    "location": "floor",
}


def _stem(word: str) -> str:
    """Reduce plurals and verb forms to one form, the same way for queries and indexed words.

    The result need not be a word: "change", "changes", "changed" and "changing" all give "chang".
    """
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 4 and word.endswith(("uses", "sses", "ches", "shes", "xes")):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for ending, shortest in (("ing", 7), ("ed", 6), ("e", 5)):
        if len(word) >= shortest and word.endswith(ending):
            return word[:-len(ending)]
    return word


_STEMMED_SYNONYMS = {
    _stem(word): {_stem(synonym) for synonym in synonyms.split()} for word, synonyms in _SYNONYMS.items()
}
_REMOVAL = {_stem("delete"), _stem("remove")}


def _abbreviates(term: str, words: set[str]) -> bool:
    """Whether the term is a short form of one of the words, such as "config" for "configuration"."""
    return len(term) > 3 and any(len(word) >= len(term) + 4 and word.startswith(term) for word in words)


def _words(text: str) -> set[str]:
    """Split text and camelCase names into lowercase stemmed words."""
    return {_stem(word.lower()) for word in re.findall(r"[A-Z]+(?![a-z])[0-9]*|[A-Z]?[a-z]+[0-9]*|[0-9]+", text)}


# Related methods scoring below this share of the best match are left out.
RELATED_CUTOFF = 0.6
# Filler words that are never part of what someone is looking for in a method name.
_FILLERS = frozenset("a an the my our of".split())


def search_terms(keyword: str) -> list[str]:
    """Split a search into lowercase terms, without articles and similar filler words."""
    terms = keyword.lower().split()
    return [term for term in terms if term not in _FILLERS] or terms


class MethodSearch:
    """Find SDK methods from everyday phrases, using related words and method descriptions."""

    def __init__(self, methods: Mapping[str, Iterable[str]], resolve: Callable[[str, str], Callable]):
        self._methods = methods
        self._resolve = resolve
        self._entries: list[tuple] | None = None  # built on the first fallback search

    def _index(self) -> list[tuple]:
        if self._entries is None:
            entries = []
            # Methods on the same thing share their details, because the parameters of
            # updateNetworkWirelessSsid also tell what getNetworkWirelessSsid returns
            shared: dict[tuple[str, str], set[str]] = {}
            for section, names in self._methods.items():
                for name in names:
                    doc = inspect.getdoc(self._resolve(section, name)) or ""
                    summary = doc.partition("\n")[0]
                    details = _words(summary) | _words(" ".join(_DOC_PARAMETER.findall(doc)))
                    subject = shared.setdefault((section, re.sub(r"^(get|update|create|delete)", "", name)), set())
                    subject |= details
                    entries.append((section, name, _words(name) | _words(section), subject))
            self._entries = entries
        return self._entries

    def related(self, keyword: str, section: str | None = None) -> list[tuple[str, str]]:
        """Methods matching the meaning of the phrase, best first.

        Rare words count for more, and a word that matches nothing does not hide the rest.
        """
        text = keyword.lower()
        for pattern, replacement in _PHRASES.items():
            text = re.sub(rf"\b(?:{pattern})\b", replacement, text)
        spoken = re.findall(r"[a-z0-9]+", text)
        spoken = [word for word in spoken if word not in _STOPWORDS] or spoken
        entries = [entry for entry in self._index() if section in (None, entry[0])]
        scores = [0.0] * len(entries)
        terms = list(dict.fromkeys(_stem(word) for word in spoken))
        for term in terms:
            related = _STEMMED_SYNONYMS.get(term, set())
            points = [
                max(
                    4 * (term in name),
                    3 * _abbreviates(term, name),
                    (2.5 + 0.5 * len(related & name)) * bool(related & name),
                    2 * (term in details),
                    1.5 * bool(related & details),
                )
                for _, _, name, details in entries
            ]
            matches = sum(point > 0 for point in points)
            if matches:
                weight = math.log(1 + len(entries) / matches)
                scores = [score + weight * point for score, point in zip(scores, points)]
        removing = not _REMOVAL.isdisjoint(terms)
        ranked = []
        for score, (name_section, method, name, _) in zip(scores, entries):
            if score:
                # "networks" is more likely to mean getOrganizationNetworks than getNetwork, and
                # among similar matches the method with the fewest other words is the most direct
                score += method.lower().endswith(tuple(spoken)) - 0.3 * len(name)
                if method.startswith(("delete", "remove")) and not removing:
                    score /= 2  # don't suggest a deletion to someone who did not ask for one
                ranked.append((-score, method, name_section))
        ranked.sort()
        return [
            (name_section, method) for score, method, name_section in ranked
            if score <= ranked[0][0] * RELATED_CUTOFF
        ]
