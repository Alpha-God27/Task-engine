import pytest

from workflow_engine.instances.contract import InstanceStoreContract
from workflow_engine.instances.memory import InMemoryInstanceStore


class TestInMemoryInstanceStore(InstanceStoreContract):
    @pytest.fixture
    def store(self):
        return InMemoryInstanceStore()
