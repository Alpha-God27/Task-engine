"""An in-memory HandleBackend, so UDFs can be unit tested with no database."""

from task_engine.udf.testing import InMemoryBackend

__all__ = ["InMemoryBackend"]
