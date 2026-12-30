import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def capture():
    """Bus traffic of an invented installation, both buses (fixtures/make_sample_bus.py)."""
    return [json.loads(line) for line in open(FIXTURES / "capture-sample.jsonl")]
