import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("BROWSERBASE_API_KEY", None)  # tests never touch a real browser


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path, monkeypatch):
    import app.browser as browser
    import app.posts as posts

    monkeypatch.setattr(browser, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(posts, "RUNTIME_DIR", tmp_path)
    return tmp_path
