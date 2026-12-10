"""generative_agents.utils.namespace"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional
import copy


_CTX_MAP: ContextVar[Optional[dict]] = ContextVar("generative_agents_map", default=None)


class GenerativeAgentsMap:
    """Namespace map for Land — uses isolated ContextVar store when active, else global MAP."""

    MAP = {}

    @classmethod
    def _store(cls) -> dict:
        ctx = _CTX_MAP.get()
        return ctx if ctx is not None else cls.MAP

    @classmethod
    @contextmanager
    def use_context(cls, store: Optional[dict] = None):
        target = store if store is not None else {}
        token = _CTX_MAP.set(target)
        try:
            yield target
        finally:
            _CTX_MAP.reset(token)

    @classmethod
    def set(cls, key: str, value: Any):
        cls._store()[key] = value

    @classmethod
    def get(cls, key: str, default: Optional[Any] = None):
        return cls._store().get(key, default)

    @classmethod
    def clone(cls, key: str, default: Optional[Any] = None):
        return copy.deepcopy(cls.get(key, default))

    @classmethod
    def delete(cls, key: str):
        store = cls._store()
        if key in store:
            return store.pop(key)
        return None

    @classmethod
    def contains(cls, key: str):
        return key in cls._store()

    @classmethod
    def reset(cls):
        ctx = _CTX_MAP.get()
        if ctx is not None:
            ctx.clear()
        else:
            cls.MAP = {}


class GenerativeAgentsKey:
    """Keys for the LandMap"""

    GAME = "game"
    TIMER = "timer"
    MODELS = "models"
