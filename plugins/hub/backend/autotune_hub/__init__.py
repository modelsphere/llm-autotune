"""The Baseline Hub, as a plugin of LLM AutoTune: tracks (a model on a card
type, with its rules and benchmark), entries measured as managed campaigns,
boards, and forwarding to an external contest board.

Enabled with AUTOTUNE_PLUGINS=hub. What it adds is assembled in `plugin.py`;
what other plugins may import is `public.py`.
"""

from autotune_hub.plugin import plugin

__all__ = ["plugin"]
