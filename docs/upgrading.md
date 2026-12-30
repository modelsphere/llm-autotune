# Upgrading

## Benchmark submissions

1. Drain submissions and pause AutoTune workers before changing protocols.
   Record current run IDs, LLMBench IDs and both database backup points.
2. Apply LLMBench migrations through `011_submission_keys` using its migration
   hook. Roll out the corresponding API and workers. An image-only update
   skips the migration. Check that every API replica accepts an authenticated
   `GET /submissions/idempotency` and returns `{"supported":true}`.
3. Upgrade AutoTune. Its supervisor sends a keyed `PUT` per run. Forward
   `Idempotency-Key` through the proxy and allow PUT on the benchmark
   submission route. Keep the same LLMBench account and platform secret
   across retries. If an acknowledgment is lost, a retry within that run
   can retrieve the original ID. A new run deliberately gets a fresh key.

For a deployment still on an older LLMBench, set
`AUTOTUNE_LLMBENCH_LEGACY_SUBMIT=true` on the AutoTune worker **before**
resuming jobs. This explicitly selects unkeyed POST. Ambiguous responses
stop with [submission_unknown](guide/troubleshooting.md#runs-fail).
A worker crash before the local transaction commits can still duplicate a
legacy submission. Reconcile outstanding work before restarting it.
The default worker never changes a keyed request to POST, even if an old
replica answers the capability check after a restart.

To roll back, pause dispatch, drain or reconcile all submissions, and stop
keyed writers before downgrading LLMBench. Downgrading below 011 drops the
key mappings. Applying 011 again cannot recover them. Keep traffic paused
if any prior request is unresolved. A shared-secret rotation can produce
HTTP 409 on older keys. Check the existing measurement before any new run.

## Workspace agent selection

Core revision `061_agent_selection` adds `agent_kinds.exclude_from_auto`.
Existing registrations keep their previous eligibility. During a rolling
upgrade, wait for all API replicas and the UI to be updated before importing
a new `tuning-agent` or setting a default. Older versions ignore this flag
and the site default. Review existing active versions before enabling imports.

Before rolling back, record the pinned version and parameters, clear the site
default and archive any active `tuning-agent` versions that must stay out of
automatic selection. Downgrading drops the exclusion flag. Reapplying the
migration cannot recover the distinction between old and new imports.
Verify the eligible versions before reopening workspace creation.

## Run and job controls

Core revision 059 records the submitting account for new one-off API jobs.
Run stops and job cancellations check the account behind a browser session
or API key. A Workspace job uses its Workspace owner. Managed evaluations
stay hands-off for operators as well as participants.

Historical one-off jobs have only an audit label. For a live legacy job,
ask an administrator to cancel it. Use the originating plugin for plugin
jobs. A retry with the same label and idempotency key as an unowned API
job returns HTTP 409. Check the original job before submitting more work.
Downgrading past 059 removes the recorded account identifiers. Re-upgrading
leaves those jobs under administrator control.

Hand-off receipts and unpublished previews are visible to the evidence
owner and administrators. For a workspace, send its verified final result
as `evidence.workspace`. A tournament requires Arena approval. Direct
`evidence.job` submissions are for standalone measurements owned by the
caller. An administrator can handle historical jobs without a recorded
account. Public Hub entries and benchmark history remain readable.

## Dataset retries in migration 060

Migration `060_dataset_submitter` adds a nullable submitting account and a
unique constraint on account and retry key. It preserves existing datasets
and historical duplicate keys. For each new dataset, use a distinct
`Idempotency-Key` (up to 128 characters). Retry the same request with the
same account and key if the connection drops. Only the winning request
starts the build. A retry matching an older, unowned dataset and actor
returns HTTP 409. Check the existing record before starting a new build.

Only the submitting account or an administrator can delete dataset content
through `DELETE /api/v1/datasets/{id}`. Setup records the workspace owner
when it creates a dataset. An administrator handles older records without
an account. Scheduled retention still runs automatically and leaves data
in use by an active job or workspace in place.

Apply the schema before starting the new API. Drain old writers before
relying on per-account retries. Downgrading below 060 drops the owner
column and constraint. Keep a backup if those mappings must be restored.

## One-time migration for legacy resources and Hub tracks

**Plan a maintenance window** if the AutoTune database still has `machines`
or Hub stores track settings directly in `baseline_tracks` without
`current_revision_id`. Core migration 049 renames `machines` to `nodes` and
`runs.machine_id` to `node_id`. Hub migrations 013 and 014 replace the old
placement and evaluation columns. The previous API and worker need those
names even for reads. Helm runs its schema hook while those pods are still
live, so the hook refuses this transition before changing the schema.

1. Block new submissions and edits, drain the old workers and verify that
   leases have been released. Stop the old AutoTune API and workers. Keep
   the LLMBench export API available with edits frozen. Back up both databases
   and related storage in the same write-free window. Retain the old images,
   configuration and database grants.
2. Run the new backend image as a one-off process. Use its normal working
   directory, the target database settings and the same `AUTOTUNE_PLUGINS`
   as the new API and worker. For legacy Hub tracks, configure LLMBench read
   access and capture the bound benchmarks **before** changing either
   database. Use a new path on a private volume shared with the migrator.

   ```sh
   export TRACK_DATABASE_URL="${AUTOTUNE_SYNC_DATABASE_URL:?}"
   unset AUTOTUNE_TRACK_ARCHIVE
   python -m autotune_hub.migrations.track_conversion --capture /private/tracks.json
   export AUTOTUNE_TRACK_ARCHIVE=/private/tracks.json
   python -m autotune_hub.migrations.track_conversion
   ```

   Inspect missing definitions and unresolved references. Every open track
   must have a verified export matching its benchmark slug, ID and config
   hash. Keep retired tracks with missing evidence identifiable. Keep the
   archive private and mount it read-only at the same path for migration.
   Fresh installs and tracks already on revisions skip the export.
3. Upgrade LLMBench before enabling new submissions. With old AutoTune
   processes still stopped, run the following in the new AutoTune image.
   Confirm the database URL and plugin selection again if starting a new
   container. For legacy Hub, pass `AUTOTUNE_TRACK_ARCHIVE` to this process.

   ```sh
   python -m app.db.bootstrap --schema-only
   ```

   Confirm the Core and enabled plugin revisions, node bindings, job state,
   track references and expected ranking changes. Old queued Hub entries
   lacking a verifiable benchmark pin must be resubmitted. For a measurement-only
   benchmark, submit through a track so its revision supplies the evaluation
   rules. A free-form entry's target metric alone cannot supply those rules.
   The scheduler aborts queued entries missing these rules before allocating a
   GPU. Entries with valid pinned rules keep them. Keep the ingress closed
   until checks pass. The normal Helm upgrade can now repeat the schema
   step without the archive and start the new services. Run the full bootstrap
   separately if the deployment has no install or upgrade hook.
4. If a migration fails, check each version table before restarting anything.
   Core and the plugins commit independently. If the schema changed, keep
   old processes stopped. Resolve the issue and repeat the offline step or
   restore the matching backups to empty databases, reconcile any later
   writes and verify the old services before reopening traffic. A Helm
   rollback alone cannot undo the resource conversion.

## How the schema is applied

On install the chart runs `python -m app.db.bootstrap` as a post-install
Job. The worker waits for the version tables. On upgrade the pre-upgrade
Job runs `python -m app.db.bootstrap --schema-only --rolling-upgrade`.
It checks compatibility with live pods before the release replaces them.
Bootstrap checks the enabled plugins' inputs before migrating Core, then
upgrades each plugin in dependency order. The post-upgrade Job runs the
full bootstrap with the new settings and seeds missing records.

A fresh database gets the current model schema and a stamp at head.
An existing database with an Alembic revision follows its migration chain.
If existing tables have no revision, bootstrap fills missing tables and
stamps the current schema. Reconcile any legacy schema without a revision
before invoking bootstrap.

## Image pins and config IDs

A new config with an explicit image digest includes that pin in its
`config_hash`. Two builds published under the same tag can therefore be
measured independently. Reimporting an existing pinned config reuses its
original ID and hash. Existing jobs and measurements keep their references.

If an older import stored only a tag in the launch recipe, reimport the
pinned document to create a pinned config for future jobs. A digest observed
at runtime does not retroactively pin the old recipe. Use the config ID or
hash returned by the import or launch preview.

## Migrations

Databases at `037_recipe_outputs` (Campaign) and `044_recipe_outputs`
(Job) both upgrade through `044_merge_recipe_outputs`. This preserves
existing catalog records and lets a Job save a recipe without a Campaign.
Follow the [offline procedure](#one-time-migration-for-legacy-resources-and-hub-tracks)
when crossing the resource conversion. Manually stamping a revision
would skip the column and foreign key changes.

For subsequent rolling upgrades, old and new application versions must
both be able to use the intermediate schema. Keep PostgreSQL persistence
enabled anywhere the data matters. A restart with
`postgresql.storage.enabled=false` empties the database.

Two things an upgrade cannot change: the Postgres volume's size and storage
class (a StatefulSet's volume claim is fixed once created), and the
`runLogs` claim's storage class. `helm uninstall` leaves the Postgres volume
behind: a new install in the same namespace finds the old database, which keeps
its old password. Reuse the old `postgresql.password`, or delete the claim
(`data-<release>-llm-autotune-postgresql-0`) to start clean.
`deploy/quickstart.sh down` deletes the namespaces and the volumes with them. A plugin's
tables migrate on their own chain, in their own version table
([plugins](plugins.md)).

## Versions

The chart deploys the images tagged with its `appVersion`, so upgrading the chart
upgrades the platform. Set `image.tag` to hold the images at one version while
the chart moves, or to run a release candidate (`0.1.0-rc1`).
