"""Derived native-read files. Authoritative bodies/envelopes live in the object store."""

import hashlib
import json
from pathlib import Path
from uuid import UUID

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ByteRange, ObjectRef
from agent_context_hub.domain.sync import Chunk
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


class FileDeliveries:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout

    async def publish(
        self,
        delivery_id: str,
        index: int,
        span: ByteRange,
        body: ObjectRef,
        envelope: ObjectRef,
        raw: bytes,
    ) -> Chunk:
        identifier = UUID(delivery_id).hex
        if not 0 <= index <= 999999:
            raise HubError(ErrorCode.INVALID_INPUT)
        path = self.layout.child("deliveries", f"{identifier}-{index:06d}.txt")

        def write() -> None:
            path.parent.mkdir(exist_ok=True)
            if path.exists():
                if path.read_bytes() != raw:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
            else:
                atomic_write(self.layout, path, raw)

        try:
            await finish_io(write)
        except OSError as exc:
            raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc
        literal = path.as_posix().replace("'", "''")
        command = f"Get-Content -LiteralPath '{literal}' -Raw -Encoding utf8"
        arguments = json.dumps(
            {"cmd": command, "max_output_tokens": 10000, "login": False}, ensure_ascii=True
        )
        code = (
            '// @exec: {"max_output_tokens": 10000}\n'
            + "const result = await tools.exec_command("
            + arguments
            + ");\n"
            + "if (result.exit_code !== 0 || result.session_id != null) "
            + '{ throw new Error("Read incomplete"); }\n'
            + "text(result.output);"
        )
        return Chunk(index, span, body, envelope, str(path), code)

    async def verify(self, chunk: Chunk) -> None:
        def check() -> None:
            path = self.layout.child(
                "deliveries",
                UUID(Path(chunk.path).name.split("-")[0]).hex + f"-{chunk.index:06d}.txt",
            )
            if str(path) != chunk.path:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            raw = path.read_bytes()
            if (
                len(raw) != chunk.envelope.size
                or hashlib.sha256(raw).hexdigest() != chunk.envelope.sha256
            ):
                raise HubError(ErrorCode.STORAGE_CORRUPT)

        try:
            await finish_io(check)
        except (OSError, ValueError) as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc
