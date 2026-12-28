# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: MIT

import hmac
import json
import os
from typing import Any, Callable, Iterable, Mapping, MutableMapping


DEFAULT_MERAKI_BASE_URL = "https://api.meraki.com/api/v1"
DEFAULT_MERAKI_CALLER = "MagicMCP CiscoDevNet"
CONFIRM_DESTRUCTIVE_ACTION_PARAM = "confirm_destructive_action"

# Meraki SDK sections exposed by the dynamic server and inspected by inspect_tools.py
SDK_SECTIONS = [
    'organizations',
    'networks',
    'devices',
    'wireless',
    'switch',
    'appliance',
    'camera',
    'cellularGateway',
    'campusGateway',
    'sensor',
    'sm',
    'insight',
    'licensing',
    'administered',
    'spaces',
    'wirelessController',
]

READ_ONLY_PREFIXES = ("get", "list")

# Leading verbs of every non-read method in the Meraki SDK that have been reviewed.
# Classification fails closed: anything that is not a read is treated as a write
# whether or not its verb is listed here. The list exists so that
# tests/test_config_and_safety.py fails when an SDK upgrade introduces a new verb,
# prompting a review of whether it also belongs in DESTRUCTIVE_PREFIXES.
WRITE_PREFIXES = (
    "add",
    "assign",
    "attach",
    "batch",
    "bind",
    "blink",
    "bulk",
    "cancel",
    "certificates",
    "checkin",
    "claim",
    "clip",
    "clone",
    "combine",
    "commit",
    "connect",
    "create",
    "cycle",
    "declare",
    "defer",
    "delete",
    "detach",
    "disable",
    "disconnect",
    "dismiss",
    "enable",
    "exclusions",
    "generate",
    "httpsi",
    "install",
    "lock",
    "modify",
    "move",
    "preview",
    "protection",
    "provision",
    "publish",
    "reassign",
    "reboot",
    "recalculate",
    "refresh",
    "release",
    "remove",
    "renew",
    "reorder",
    "restore",
    "revoke",
    "rollbacks",
    "set",
    "shutdown",
    "split",
    "stop",
    "swap",
    "unbind",
    "unenroll",
    "uninstall",
    "update",
    "validate",
    "vmx",
    "wipe",
)
# Operations that need explicit confirmation: they delete data, take devices or
# networks out of service, or move them somewhere else.
DESTRUCTIVE_PREFIXES = (
    "delete",
    "remove",
    "release",
    "wipe",
    "unenroll",
    "uninstall",
    "revoke",
    "detach",
    "cycle",
    "disable",
    "disconnect",
    "move",
    "reboot",
    "shutdown",
    "split",
    "swap",
    "unbind",
)
# Some endpoints put the verb last, e.g. bulkOrganizationNetworksGroup...Delete,
# create...AssignmentsBulkDelete and createNetworkApplianceDevicesRedundancySwap.
DESTRUCTIVE_SUFFIXES = ("Delete", "Swap")
# Methods whose verb is harmless elsewhere: this one returns a new API key in plain text.
DESTRUCTIVE_METHODS = ("generateAdministeredIdentitiesMeApiKeys",)

# An action batch wraps other operations, so it needs confirmation when any action
# does. Operations outside this list (destroy, remove, unbind, split, ...) need it.
ACTION_BATCH_CREATE_METHOD = "createOrganizationActionBatch"
SAFE_BATCH_OPERATIONS = (
    "create",
    "update",
    "claim",
    "bind",
    "assign",
    "bulk_create",
    "batch_create",
    "batch_update",
)

_TRUE_VALUES = {"1", "true", "yes", "y", "on"}
_FALSE_VALUES = {"0", "false", "no", "n", "off"}


def to_json(data: Any) -> str:
    """Serialize a tool response as compact JSON.

    Tool output is read by a model, not a person: indentation carries no information
    and costs roughly 40% more tokens on typical Meraki list responses.
    """
    return json.dumps(data, separators=(",", ":"))


# Some responses wrap their list in an object, next to paging details
_LIST_WRAPPERS = ("items", "events")
_FIELD_NAMES_LIMIT = 60


def select_fields(data: Any, fields: Iterable[str]) -> tuple[Any, list[str]]:
    """Keep only the given fields of a response; return it with the fields that were not found.

    A dot reaches into objects and lists: "lan.ip" keeps the ip inside lan. For a list, and
    for a list wrapped as {"items": [...]}, the fields are those of each entry.
    """
    fields = list(dict.fromkeys(fields))
    if isinstance(data, dict):
        for wrapper in _LIST_WRAPPERS:
            if isinstance(data.get(wrapper), list) and not any(field.split(".")[0] in data for field in fields):
                entries, not_found = select_fields(data[wrapper], fields)
                return {**data, wrapper: entries}, not_found

    found = set()

    def pick(value: Any, wanted: list[tuple[str, str]]) -> Any:
        """wanted holds each full field name with the part of its path that is left at this level."""
        if isinstance(value, list):
            if not value:
                found.update(field for field, _ in wanted)  # nothing to judge the name by
            return [pick(entry, wanted) for entry in value]
        if not isinstance(value, dict):
            if value is None:
                found.update(field for field, _ in wanted)
            return value
        deeper: dict[str, list[tuple[str, str]]] = {}
        whole = set()
        for field, path in wanted:
            key, _, rest = path.partition(".")
            if key not in value:
                continue
            if rest:
                deeper.setdefault(key, []).append((field, rest))
            else:
                whole.add(key)
                found.add(field)
        picked = {}
        for key, entry in value.items():
            if key in deeper:
                inner = pick(entry, deeper[key])
                if key not in whole and isinstance(entry, (dict, list, type(None))):
                    picked[key] = inner
            if key in whole:
                picked[key] = entry
        return picked

    selected = pick(data, [(field, field) for field in fields])
    return selected, [field for field in fields if field not in found]


def field_names(data: Any) -> list[str]:
    """List the names select_fields accepts for this response, such as "name" and "lan.ip"."""
    if isinstance(data, dict):
        for wrapper in _LIST_WRAPPERS:
            if isinstance(data.get(wrapper), list):
                data = data[wrapper]
                break
    names: dict[str, None] = {}

    def collect(value: Any, prefix: str) -> None:
        if isinstance(value, list):
            for entry in value:
                collect(entry, prefix)
        elif isinstance(value, dict):
            for key, entry in value.items():
                names[prefix + key] = None
                if prefix.count(".") < 2:
                    collect(entry, f"{prefix}{key}.")

    collect(data, "")
    # Names on the outside first, so that a cut leaves out only the deepest ones
    return sorted(names, key=lambda name: name.count("."))[:_FIELD_NAMES_LIMIT]


def parse_bool(value: Any, default: bool = False) -> bool:
    """Parse common environment/tool boolean values."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    return default


def env_bool(name: str, default: bool = False) -> bool:
    return parse_bool(os.getenv(name), default)


def get_read_only_mode(default: bool = True) -> bool:
    """Return read-only mode, supporting READ_ONLY_MODE and READ_ONLY."""
    if os.getenv("READ_ONLY_MODE") is not None:
        return env_bool("READ_ONLY_MODE", default)
    if os.getenv("READ_ONLY") is not None:
        return env_bool("READ_ONLY", default)
    return default


def get_meraki_base_url() -> str:
    configured = os.getenv("MERAKI_BASE_URL", DEFAULT_MERAKI_BASE_URL).strip()
    return configured or DEFAULT_MERAKI_BASE_URL


def get_meraki_caller() -> str:
    configured = os.getenv("MERAKI_PYTHON_SDK_CALLER", "").strip()
    return configured or DEFAULT_MERAKI_CALLER


def is_read_only_operation(method_name: str) -> bool:
    normalized = method_name.lower()
    return any(normalized.startswith(prefix) for prefix in READ_ONLY_PREFIXES)


def is_write_operation(method_name: str) -> bool:
    """Treat every method that is not a known read as a write (fail closed)."""
    return not is_read_only_operation(method_name)


def is_destructive_operation(method_name: str) -> bool:
    if is_read_only_operation(method_name):
        return False
    normalized = method_name.lower()
    return (
        any(normalized.startswith(prefix) for prefix in DESTRUCTIVE_PREFIXES)
        or method_name.endswith(DESTRUCTIVE_SUFFIXES)
        or method_name in DESTRUCTIVE_METHODS
    )


def unsafe_batch_actions(actions: Any) -> list[str]:
    """Describe the actions of a batch that need confirmation (fails closed on unknown input)."""
    if not isinstance(actions, list):
        return ["unrecognized actions value"]
    unsafe = []
    for action in actions:
        operation = action.get("operation") if isinstance(action, Mapping) else None
        if operation not in SAFE_BATCH_OPERATIONS:
            resource = action.get("resource") if isinstance(action, Mapping) else None
            unsafe.append(f"{operation} {resource}")
    return unsafe


def pop_destructive_confirmation(params: MutableMapping[str, Any]) -> bool:
    value = params.pop(CONFIRM_DESTRUCTIVE_ACTION_PARAM, False)
    return parse_bool(value, default=False)


def write_blocked_payload(method_name: str) -> dict[str, Any]:
    return {
        "error": "Write operation blocked - READ_ONLY_MODE is enabled",
        "method": method_name,
        "hint": "Set READ_ONLY_MODE=false in the MCP client env or process environment",
    }


def destructive_confirmation_required_payload(
    method_name: str, batch_actions: list[str] | None = None
) -> dict[str, Any]:
    payload = {
        "error": "Destructive operation requires explicit confirmation",
        "method": method_name,
        "confirmation_required": True,
        "confirmation_parameter": CONFIRM_DESTRUCTIVE_ACTION_PARAM,
        "hint": (
            "Do not confirm this yourself. Tell the user exactly what will change and on which target, "
            f"and only after they approve repeat the call with {CONFIRM_DESTRUCTIVE_ACTION_PARAM}=true"
        ),
    }
    if batch_actions:
        payload["actions_requiring_confirmation"] = batch_actions[:20]
        payload["actions_requiring_confirmation_count"] = len(batch_actions)
    return payload


def guard_write_operation(
    method_name: str,
    read_only_mode: bool,
    confirm_destructive_action: Any = False,
    params: Mapping[str, Any] | None = None,
) -> str | None:
    if read_only_mode and is_write_operation(method_name):
        return to_json(write_blocked_payload(method_name))
    batch_actions = (
        unsafe_batch_actions((params or {}).get("actions"))
        if method_name == ACTION_BATCH_CREATE_METHOD
        else []
    )
    needs_confirmation = bool(batch_actions) or is_destructive_operation(method_name)
    if needs_confirmation and not parse_bool(confirm_destructive_action, default=False):
        return to_json(destructive_confirmation_required_payload(method_name, batch_actions))
    return None


# Tools that never change anything but whose names do not start with a read prefix.
READ_ONLY_TOOLS = ("call_meraki_api_read", "preview_change", "search_methods", "cache_stats")


def tool_annotation_hints(tool_name: str) -> dict[str, bool]:
    """MCP hints that let clients ask the user before a tool that can change something.

    Fails closed: a tool counts as destructive unless it is known to only read.
    """
    read_only = tool_name in READ_ONLY_TOOLS or is_read_only_operation(tool_name)
    return {"readOnlyHint": read_only, "destructiveHint": not read_only}


###################
# CLIENT LISTS
###################

# Meraki's network clients endpoint omits clients when pages are large and is slow when
# they are small, and nothing in its response says that clients are missing.
CLIENTS_PER_PAGE = 25
CLIENTS_MAX_PAGES = 10
# Later pages sometimes stall. One larger page still answers quickly, with fewer clients.
CLIENTS_FALLBACK_PER_PAGE = 100

# SDK settings for a separate client that fetches client lists. The iterator hands over
# each page before requesting the next, so a failure does not discard the pages already
# read, and a stalled page is given up on after one attempt instead of three of 60 seconds.
CLIENTS_SDK_OPTIONS = {
    "use_iterator_for_get_pages": True,
    "maximum_retries": 1,
    "single_request_timeout": 30,
}


class ClientList(list):
    """Clients of a network; `page_failed` is True when a page could not be read."""

    page_failed = False


def fetch_network_clients(get_clients: Callable, network_id: str, **kwargs: Any) -> ClientList:
    """Read a network's clients page by page, keeping what was read if a page fails.

    get_clients is getNetworkClients of an SDK client created with CLIENTS_SDK_OPTIONS.
    After a failed page, one larger page is requested and merged in by client ID. The
    error is raised if that leaves nothing to return, or if the request itself is invalid.
    """
    import meraki

    found: dict[Any, Any] = {}

    def read(**params: Any) -> None:
        for client in get_clients(network_id, **params):
            found.setdefault(client.get("id") or len(found), client)

    page_failed = False
    try:
        read(**kwargs)
    except meraki.exceptions.APIError as error:
        status = getattr(error, "status", None) or 0
        if 400 <= status < 500 and status != 429:
            raise
        page_failed = True
        try:
            read(**{**kwargs, "perPage": CLIENTS_FALLBACK_PER_PAGE, "total_pages": 1})
        except meraki.exceptions.APIError:
            if not found:
                raise
    clients = ClientList(found.values())
    clients.page_failed = page_failed
    return clients


def clients_note(per_page: int, max_pages: int, page_failed: bool = False) -> str:
    if page_failed:
        return (
            "This list is incomplete: Meraki failed to return one of the pages, so it holds only the clients "
            "that could be read. Do not treat it as an exact count. Try again later or use a shorter timespan."
        )
    return (
        f"This list may be incomplete: Meraki can omit clients, more so with larger pages, and at most "
        f"{max_pages} pages of {per_page} were read. Do not treat it as an exact count. For better coverage "
        "use a smaller page size, more pages or a shorter timespan."
    )


###################
# HTTP TRANSPORT SECURITY
###################

MCP_AUTH_TOKEN_ENV = "MCP_AUTH_TOKEN"
ALLOW_UNAUTHENTICATED_ENV = "MCP_ALLOW_UNAUTHENTICATED"
HTTP_TRANSPORTS = ("http", "streamable-http", "sse")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
MIN_AUTH_TOKEN_LENGTH = 32


def get_auth_token() -> str | None:
    """Return the bearer token required by the HTTP transports, or None when unset."""
    token = os.getenv(MCP_AUTH_TOKEN_ENV, "").strip()
    return token or None


def normalize_transport(transport: str) -> str:
    """Map the MCP_TRANSPORT value to the name FastMCP uses."""
    return "streamable-http" if transport == "http" else transport


class BearerTokenMiddleware:
    """ASGI middleware that rejects HTTP requests without the configured bearer token.

    Every HTTP request must send ``Authorization: Bearer <token>``. Lifespan events
    pass through so the MCP session manager can start and stop normally.
    """

    def __init__(self, app: Callable, token: str):
        if not token:
            raise ValueError("token must not be empty")
        self.app = app
        self._token = token.encode()

    def _is_authorized(self, scope: dict) -> bool:
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                scheme, _, credentials = value.strip().partition(b" ")
                return scheme.lower() == b"bearer" and hmac.compare_digest(credentials.strip(), self._token)
        return False

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] not in ("http", "websocket") or self._is_authorized(scope):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        body = to_json({
            "error": "unauthorized",
            "message": f"Send 'Authorization: Bearer <token>' with the value of {MCP_AUTH_TOKEN_ENV}",
        }).encode()
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="meraki-magic-mcp"'),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def missing_auth_error(host: str, token: str | None) -> str | None:
    """Return why the HTTP transport must not start, or None when it may.

    Without a token, a server on a non-loopback address is open to anyone who can reach
    the port. That includes websites open in a browser on the same machine (DNS
    rebinding), because the MCP SDK only validates the Host header on loopback binds.
    """
    if token is not None or host in LOOPBACK_HOSTS or env_bool(ALLOW_UNAUTHENTICATED_ENV):
        return None
    return (
        f"FATAL: refusing to serve HTTP on {host} without authentication. Set {MCP_AUTH_TOKEN_ENV}, e.g. to the "
        "output of: python -c \"import secrets; print(secrets.token_urlsafe(32))\". Or bind MCP_HOST to 127.0.0.1. "
        f"Set {ALLOW_UNAUTHENTICATED_ENV}=true only if something else controls access to the port."
    )


def http_security_warnings(host: str, token: str | None) -> list[str]:
    """Return warnings about an HTTP deployment's exposure, for printing at startup."""
    warnings = []
    if token is None and host not in LOOPBACK_HOSTS:
        warnings.append(
            f"WARNING: HTTP transport is bound to {host} without authentication. Anyone who can "
            f"reach this port can use the server with your Meraki API key. Set {MCP_AUTH_TOKEN_ENV} "
            "to require a bearer token, or bind MCP_HOST to 127.0.0.1."
        )
    if token is not None and len(token) < MIN_AUTH_TOKEN_LENGTH:
        warnings.append(
            f"WARNING: {MCP_AUTH_TOKEN_ENV} is shorter than {MIN_AUTH_TOKEN_LENGTH} characters. "
            "Generate a stronger one, e.g. with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    return warnings


def serve_http(app: Callable, host: str, port: int) -> None:
    """Serve an ASGI app with uvicorn (the same server FastMCP uses for its HTTP transports)."""
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
