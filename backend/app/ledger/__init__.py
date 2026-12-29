"""The ledger: records every feature shares (configs and their measurements).

A Hub entry, a campaign's run and an agent's experiment that ran the same
configuration point at the same config row, and every measurement of it is a
result linked to that row, so "what do we know about this config" is one
query rather than one per feature.
"""
