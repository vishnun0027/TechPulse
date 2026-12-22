"""Pipeline stages: collect, enrich, compose and deliver, export, purge."""

import threading
from dataclasses import dataclass, field
from typing import Any

from techpulse.settings import Config


class StageError(RuntimeError):
    """A stage did not do its job. Raised after the stage has done what it could."""


@dataclass
class StageContext:
    cfg: Config
    stop: threading.Event = field(default_factory=threading.Event)
    stats: dict[str, Any] = field(default_factory=dict)
    llm: Any = None

    def stopping(self) -> bool:
        return self.stop.is_set()

    def get_llm(self) -> Any:
        if self.llm is None:
            from techpulse.llm import LLMClient

            self.llm = LLMClient(self.cfg)
        return self.llm
