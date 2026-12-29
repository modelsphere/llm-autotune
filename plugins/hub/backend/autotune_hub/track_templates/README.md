# DEPRECATED — track templates now live in the database

These YAML files are **no longer where track templates come from**, and they
will be removed in a future release.

Templates are rows of the `baseline_track_templates` table. Admins create,
edit, list or unlist, set the default and delete them in the Baseline Hub's
**Templates** tab, or through the API under `/api/baseline-hub/track-templates`.

What these files still do:

- **Seed.** Migration `hub_005` copied each file into the table once. It only
  adds names the table does not have, so it never overwrites a template edited
  in the Hub. It also set `sweeps-quality-v1` as the default and left the two
  `sweep8k-*backfill-v1` repair templates unlisted.
- **Test fixtures.** `autotune_hub.templates.seed_template()` reads them in
  tests.

Nothing resolves a template name from this directory any more, so **editing
a file here changes nothing on a running platform**. To change a template, edit
it in the Templates tab.
