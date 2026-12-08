"""(1.9) A policy's launch may name another of the campaign's images.

The campaign lists them in `policy_settings.images`; a launch naming one runs
it, with the same engine and configuration, and records it on the run.
"""
# ruff: noqa: F811  (the `night` fixture is imported, then named as a parameter)


from app.db.models import Campaign


async def _allow(http, images):
    async with http.db() as session:
        campaign = await session.get(Campaign, 1)
        campaign.policy_settings = {**(campaign.policy_settings or {}), "images": images}
        await session.commit()


