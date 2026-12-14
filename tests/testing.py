"""An in-memory HandleBackend, so UDFs can be unit tested with no database."""

from workflow_engine.udf.testing import InMemoryBackend

__all__ = ["InMemoryBackend"]
