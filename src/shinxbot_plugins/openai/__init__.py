"""OpenAI-compatible chat plugin (port of the C++ ``gpt3_5`` plugin)."""

from .plugin import OpenAIPlugin

PLUGIN = OpenAIPlugin

__all__ = ["OpenAIPlugin", "PLUGIN"]
