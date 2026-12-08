"""The plugin's tests run against the platform it is installed into, with the
plugin enabled: AUTOTUNE_PLUGINS is set before `app` is first imported, so
app.main mounts the plugin's routers exactly as a deployment would."""

import os

os.environ.setdefault("AUTOTUNE_PLUGINS", "hub,pricing")
# The plugins' tests read the agent API, which a deployment turns on.
os.environ.setdefault("AUTOTUNE_AGENT_API_ENABLED", "true")
# The LLMBench these plugins run against names its replay module this; the
# deployment says so (AUTOTUNE_LLMBENCH_REPLAY_MODULE).
os.environ.setdefault("AUTOTUNE_LLMBENCH_REPLAY_MODULE", "replay_tencent")
