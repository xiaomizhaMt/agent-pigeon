from typing import Protocol

from agent_context_hub.domain.models import NativeIdentity, ProjectKey
from agent_context_hub.domain.projects import ClientProject


class ClientProjects(Protocol):
    async def observe(
        self, identity: NativeIdentity, workdir: ProjectKey, title: str | None
    ) -> ClientProject: ...
