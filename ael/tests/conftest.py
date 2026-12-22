import pytest


@pytest.fixture(autouse=True)
def _run_store(tmp_path, monkeypatch):
    """`ael run` stores runs by default: keep them out of the working tree."""
    monkeypatch.setenv("AEL_STORE", str(tmp_path / "ael-runs.sqlite3"))
