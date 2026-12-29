"""Model prices and what a Hub track's winner is worth, as a plugin of LLM
AutoTune. Builds on the Hub (`requires=("hub",)`).

Enabled with AUTOTUNE_PLUGINS=hub,pricing.
"""

from autotune_pricing.plugin import plugin

__all__ = ["plugin"]
