import time
import uuid

from .files import json_bytes
from .paths import StoreLayout


class SystemClock:
    def now(self) -> float:
        return time.time()


class RandomIds:
    def new(self) -> str:
        return str(uuid.uuid4())


class FileDiagnostics:
    def __init__(self, layout: StoreLayout) -> None:
        self.path = layout.child("logs", "events.jsonl")

    def record(self, event: str, **identifiers: str | int) -> None:
        with self.path.open("ab") as output:
            output.write(json_bytes({"event": event, "at": time.time(), **identifiers}))
