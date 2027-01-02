import os
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent

def load(path=None):
    p = Path(path) if path else ROOT / "config.yaml"
    with open(p) as f:
        return yaml.safe_load(f) or {}

CFG   = load()
GROQ  = os.environ.get("GROQ_API_KEY", "")
ORKEY = os.environ.get("OPENROUTER_API_KEY", "")
