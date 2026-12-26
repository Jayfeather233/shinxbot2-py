"""shinxbot — an async, hot-pluggable QQ bot framework.

The public plugin API is re-exported here for third-party plugins::

    from shinxbot import Plugin, PluginContext, Message, MsgMeta, HelpLevel
"""

from shinxbot.models import HelpLevel, Message, MsgMeta
from shinxbot.plugin import Plugin, PluginContext

__all__ = [
    "HelpLevel",
    "Message",
    "MsgMeta",
    "Plugin",
    "PluginContext",
    "__version__",
]

__version__ = "2.0.0a1"
