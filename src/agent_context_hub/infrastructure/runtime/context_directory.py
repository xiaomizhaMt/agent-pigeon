"""Bounded discovery of registered, non-file context sources."""

import asyncio

from agent_context_hub.domain.endpoints import ContextSourceIdentity
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.record_sources import ListedRecordSource
from agent_context_hub.endpoints.registry import EndpointRegistry

SOURCE_LIMIT = 1000


async def record_source_rows(
    registry: EndpointRegistry,
    endpoint: str | None,
    query: str | None,
) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
    rows: list[dict[str, object]] = []
    unavailable: list[dict[str, str]] = []
    for entry in registry.entries:
        provider, name = entry.record_provider, entry.description.name
        if provider is None or endpoint not in (None, name):
            continue
        try:
            records = await asyncio.wait_for(provider.list_sources(SOURCE_LIMIT), timeout=2)
            if not isinstance(records, tuple) or len(records) > SOURCE_LIMIT:
                raise HubError(ErrorCode.SNAPSHOT_LIMIT)
            seen: set[str] = set()
            found: list[dict[str, object]] = []
            for item in records:
                if (
                    not isinstance(item, ListedRecordSource)
                    or item.native_id in seen
                    or not provider.accepts_id(item.native_id)
                ):
                    raise HubError(ErrorCode.INVALID_INPUT)
                seen.add(item.native_id)
                if query and query.casefold() not in (item.title or "").casefold():
                    continue
                found.append(
                    {
                        "session_id": ContextSourceIdentity(name, item.native_id).key,
                        "endpoint": name,
                        "title": item.title,
                        "project": item.project,
                        "last_activity": item.last_activity,
                        "kind": "read_only_source",
                        "readable": True,
                        "sendable": False,
                        "runtime_status": None,
                    }
                )
            rows.extend(found)
        except HubError as exc:
            unavailable.append({"endpoint": name, "code": exc.code.value})
        except TimeoutError:
            unavailable.append({"endpoint": name, "code": "source_discovery_timeout"})
        except Exception:
            # A provider may fail independently. Never put its exception text in the listing.
            unavailable.append({"endpoint": name, "code": "source_discovery_unavailable"})
    return rows, unavailable
