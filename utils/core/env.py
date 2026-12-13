"""Load credentials from the project's .env (git-ignored)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # utils/core/env.py -> the project folder


def load_env(required=(), path=ROOT / '.env'):
    """Return .env values as a dict, raising if any of the required keys are empty."""
    env = {}
    for line in Path(path).read_text().splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            env[key.strip()] = value.strip()

    missing = [key for key in required if not env.get(key)]
    if missing:
        raise ValueError(f"Fill these values in .env: {', '.join(missing)}")
    return env
