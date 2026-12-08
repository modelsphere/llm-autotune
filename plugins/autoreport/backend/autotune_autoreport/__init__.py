"""Performance reports written by an LLM with no agent harness, as a plugin of
LLM AutoTune: the platform plans each report's outline from what the runs
measured, the model writes the paragraphs, and the platform checks every
sentence before it saves the report through the agent API.

Enabled with AUTOTUNE_PLUGINS=autoreport (and AUTOTUNE_AGENT_API_ENABLED).
"""

from autotune_autoreport.plugin import plugin

__all__ = ["plugin"]
