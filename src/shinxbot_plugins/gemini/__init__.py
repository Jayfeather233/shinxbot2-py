"""Google Gemini chat plugin (port of the C++ ``gemini`` plugin)."""

from .plugin import GeminiPlugin

PLUGIN = GeminiPlugin

__all__ = ["GeminiPlugin", "PLUGIN"]
