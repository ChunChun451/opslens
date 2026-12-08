"""Vercel entry point: Vercel runs files in api/ as functions, and vercel.json sends every path here."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.app import app  # noqa: E402,F401
