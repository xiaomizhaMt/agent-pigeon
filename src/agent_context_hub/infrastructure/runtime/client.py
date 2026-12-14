import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from agent_context_hub.domain.errors import ErrorCode, HubError

from .files import json_bytes
from .paths import StoreLayout
from .values import integer, mapping, string


@dataclass(frozen=True)
class Connection:
    port: int
    token: str
    instance_id: str

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def connection(layout: StoreLayout, *, hook: bool = False) -> Connection:
    try:
        identity = mapping(json.loads(layout.child("identity.json").read_text(encoding="utf-8")))
        data = mapping(json.loads(layout.child("runtime.json").read_text(encoding="utf-8")))
        if data["format_version"] != 1 or data["host"] != "127.0.0.1":
            raise ValueError("runtime_format")
        if data["store_id"] != identity["store_id"]:
            raise ValueError("store_mismatch")
        port = integer(data["port"])
        token = string(data["hook_token" if hook else "token"])
        if not 0 < port <= 65535 or len(token) < 32:
            raise ValueError("runtime_format")
        return Connection(port, token, string(data["instance_id"]))
    except (OSError, ValueError, KeyError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.SERVICE_UNAVAILABLE) from exc


def call(
    target: Connection,
    path: str,
    *,
    post: bool = False,
    payload: object = None,
    timeout: float = 3,
    total_timeout: float | None = None,
    hook: bool = False,
    control: str | None = "cli",
    receiver_token: bytes | None = None,
) -> object:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + total_timeout if total_timeout is not None else None

    def remaining() -> float:
        value = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        if value <= 0:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return value

    def exchange(endpoint: str, authorized: bool, write: bool = False) -> object:
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["X-ACH-Hook-Token" if hook else "X-ACH-Token"] = target.token
            if control is not None and not hook:
                headers["X-ACH-Control"] = control
            if receiver_token is not None:
                if len(receiver_token) != 32:
                    raise HubError(ErrorCode.AUTHENTICATION)
                # This is the receiver's memory lease, NOT the Claude native token.
                headers["X-ACH-Receiver-Token"] = receiver_token.hex()
        request = urllib.request.Request(
            target.base_url + endpoint,
            data=json_bytes({} if payload is None else payload) if write else None,
            headers=headers,
        )
        with opener.open(request, timeout=remaining()) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            remaining()  # A late response cannot authorize submission.
            if len(raw) > 2 * 1024 * 1024:
                raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
            return json.loads(raw.decode("utf-8", errors="strict"))

    try:
        health = mapping(exchange("/health", False))
        if health.get("instance_id") != target.instance_id:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return exchange(path, True, post)
    except urllib.error.HTTPError as exc:
        try:
            data = mapping(json.loads(exc.read(4096).decode("utf-8")))
            if path.startswith("/v2/messaging/"):
                from agent_context_hub.domain.message_routes import RouteError

                route_code = string(data.get("code"))
                if len(route_code) <= 100 and all(c.isalnum() or c == "_" for c in route_code):
                    candidates = data.get("candidate_request_ids", [])
                    values = (
                        tuple(x for x in candidates if isinstance(x, str))
                        if isinstance(candidates, list)
                        else ()
                    )
                    minimum = data.get("minimum_bytes")
                    error = RouteError(
                        route_code, values,
                        minimum_bytes=minimum if type(minimum) is int and minimum in (2, 3, 4)
                        and route_code == "page_too_small" else None,
                    )
                    # Only fixed, public inventory categories survive the MCP proxy.
                    diagnostic = data.get("diagnostic")
                    if diagnostic == "inventory_timeout":
                        error.inventory_diagnostic = "inventory_timeout"
                    elif diagnostic == "inventory_incomplete":
                        error.inventory_diagnostic = "inventory_incomplete"
                    elif diagnostic == "inventory_duplicate":
                        error.inventory_diagnostic = "inventory_duplicate"
                    raise error from exc
            code = ErrorCode(string(data["code"]))
        except ValueError, KeyError, TypeError, HubError:
            code = ErrorCode.SERVICE_UNAVAILABLE
        raise HubError(code) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HubError(ErrorCode.SERVICE_UNAVAILABLE) from exc
