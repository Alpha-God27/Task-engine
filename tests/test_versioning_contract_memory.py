import pytest

from task_engine.versioning.contract import StoreContract
from task_engine.versioning.memory import InMemoryDefinitionStore


class TestInMemoryDefinitionStore(StoreContract):
    @pytest.fixture
    def store(self):
        return InMemoryDefinitionStore()
