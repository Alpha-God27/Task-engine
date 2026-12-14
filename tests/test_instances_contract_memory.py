import pytest

from task_engine.instances.contract import InstanceStoreContract
from task_engine.instances.memory import InMemoryInstanceStore


class TestInMemoryInstanceStore(InstanceStoreContract):
    @pytest.fixture
    def store(self):
        return InMemoryInstanceStore()
