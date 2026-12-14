import pytest

from birdfy_collector import redact


@pytest.fixture(autouse=True)
def clean_redact():
    saved = set(redact._secrets)
    redact._secrets.clear()
    yield
    redact._secrets.clear()
    redact._secrets.update(saved)
