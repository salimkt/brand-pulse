import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("BROWSERBASE_API_KEY", None)  # tests never touch a real browser
os.environ.pop("DATABASE_URL", None)         # default tests use the in-memory store
