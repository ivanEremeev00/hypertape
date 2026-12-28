import pytest

import copyharbor


@pytest.fixture(autouse=True)
def bot_data(tmp_path, monkeypatch):
    """Keep the copy bot's fixed data folder out of the real home folder."""
    from hypertape_copy import state

    monkeypatch.setattr(state, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


@pytest.fixture(autouse=True)
def wallet_lists(monkeypatch):
    """CopyHarbor's public files by URL. A missing one is an outage, so no test reaches the network."""
    files = {}

    def get_json(url, timeout=5):
        if url not in files:
            raise OSError("offline")
        return files[url]

    monkeypatch.setattr(copyharbor, "get_json", get_json)
    for name in ("FEED", "LEADERS"):
        old = getattr(copyharbor, name)
        monkeypatch.setattr(copyharbor, name, copyharbor.Source(old.url, old.parse))
    return files
