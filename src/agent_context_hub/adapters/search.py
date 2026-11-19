"""Search decoded original values, including escaped Unicode, without summarizing them."""

from collections.abc import Iterator

from agent_context_hub.domain.archive import RecordInfo
from agent_context_hub.domain.browsing import ORDINARY_KINDS
from agent_context_hub.domain.record_snapshots import MaterializedRecordInfo

from .native_content import at
from .records import strict_json


def strings(value: object, pointer: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield pointer, value
    elif isinstance(value, dict):
        for key, child in value.items():
            suffix = str(key).replace("~", "~0").replace("/", "~1")
            yield from strings(child, pointer + "/" + suffix)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from strings(child, pointer + "/" + str(index))


class NativeTextFields:
    def strings(self, record: RecordInfo, raw: bytes) -> Iterator[tuple[str, str]]:
        value = strict_json(raw)
        for part in record.parts:
            if isinstance(record, MaterializedRecordInfo) or part.kind in ORDINARY_KINDS:
                yield from strings(at(value, part.pointer), part.pointer)
