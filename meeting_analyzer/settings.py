import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
MODELS = ("gpt-6-luna", "gpt-6-sol")
ENGINES = ("local", "openai")


def load_environment():
    load_dotenv(ROOT / ".env.local", interpolate=False)
