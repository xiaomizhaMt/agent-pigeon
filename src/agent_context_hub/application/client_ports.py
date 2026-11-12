"""Native metadata lookup shared by the session directory and connection verifier."""

from typing import Protocol

from agent_context_hub.domain.native_hooks import CurrentClient


class CurrentClients(Protocol):
    async def identify(self, endpoint: str, identity: str) -> CurrentClient: ...
    async def claude_desktop(self, desktop_id: str) -> CurrentClient: ...
