import pytest

from workflow_engine.versioning.contract import StoreContract
from workflow_engine.versioning.memory import InMemoryDefinitionStore


class TestInMemoryDefinitionStore(StoreContract):
    @pytest.fixture
    def store(self):
        return InMemoryDefinitionStore()
