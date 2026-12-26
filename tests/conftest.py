import pytest


@pytest.fixture(autouse=True)
def bot_data(tmp_path, monkeypatch):
    """Keep the copy bot's fixed data folder out of the real home folder."""
    from hypertape_copy import state

    monkeypatch.setattr(state, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir()
    return tmp_path / "data"
