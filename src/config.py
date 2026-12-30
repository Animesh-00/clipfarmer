import os, yaml

def load(path="config.yaml"):
    with open(path) as f:
        return yaml.safe_load(f)

CFG   = load()
GROQ  = os.environ["GROQ_API_KEY"]
ORKEY = os.environ["OPENROUTER_API_KEY"]