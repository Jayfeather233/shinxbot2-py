"""Built-in Python ports of the default shinxbot2-plugins features.

Every direct child package exposes a ``PLUGIN`` class compatible with
``shinxbot.plugin.Plugin``.  The runtime loads built-ins through the same
plugin manager as third-party plugins, so they can be enabled, disabled and
reloaded without restarting the bot.
"""

__all__: list[str] = []
