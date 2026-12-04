import pytest
from web_helpers import WebEnv


@pytest.fixture
def env(tmp_path) -> WebEnv:
    return WebEnv(tmp_path)


@pytest.fixture
def env_plain(tmp_path) -> WebEnv:
    """An app without a slot-detail provider (hybrid mode not available)."""
    return WebEnv(tmp_path, with_detail=False)
