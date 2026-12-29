# Plugins

A plugin can add routes, pages, worker steps and its own tables.
It can also submit measurement jobs. Install the Python package in the
platform environment and list its name in `AUTOTUNE_PLUGINS`.

The [example plugin](../backend/tests/plugins/example) shows how to register
routes, count active jobs on each worker tick, seed settings and migrate data.

## What a plugin is

A package that declares a `Plugin` under the entry-point group
`llm_autotune.plugins`:

```toml
# pyproject.toml
[project.entry-points."llm_autotune.plugins"]
example = "example_plugin:plugin"
```

```python
# example_plugin/__init__.py
from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

plugin = Plugin(
    name="example",
    api_version=PLUGIN_API_VERSION,
    routers=(router,),
    tick_steps=(note_active_jobs,),
    migrations=str(Path(__file__).parent / "migrations"),
    on_bootstrap=seed,
)
```

Every hook is optional:

| hook | what the platform does with it |
|---|---|
| `routers` | mounts each FastAPI router under `/api`, after the platform's own routes, so a plugin cannot shadow one |
| `tick_steps` | calls each `step(supervisor, session)` at the start of every worker tick, so whatever a step starts is planned, scheduled and advanced in the same tick. Each step runs in a savepoint: one that raises is logged and its writes rolled back, and the tick goes on |
| `check_upgrade(connection, rolling)` | reads the existing schema and checks migration inputs before Core or any plugin migrates. `rolling` means the previous release may still serve requests. Raise to stop the upgrade. Leave this optional hook free of writes. |
| `migrations` | upgrades the plugin's own Alembic directory to head on every deploy, after the platform's schema and before seeding. The worker waits for it as it waits for the platform's |
| `on_bootstrap(engine)` | runs after the platform's own seeding on every deploy. Like that seeding, it should only add what is missing; if it fails, the failure is logged and the deploy goes on |
| `queue_waiters(supervisor, session)` | the plugin's waiters (`QueueWaiter`) in the machine queue, served in arrival order with the platform's own. See [The machine queue](#the-machine-queue) |
| `reservations(session, machine)` | machines the plugin holds (`Reservation`) for work awaiting placement; everyone else treats them as taken |
| `submission_extras(session, run, context)` | fields for the run's LLMBench submission; `contributor` and `source_url` replace the platform's, anything else is added to the body |
| `run_overlay(session, run, campaign)` | what the plugin knows about a run it started for a request of its own, for the run's agent documents (`RunOverlay`, see [Runs in the agent API](#runs-in-the-agent-api)) |
| `finalize_comparison(document, benchmarks)` | amend the JSON comparison before the agent API returns or saves it. The benchmark parts are keyed by run ID. Put report data under `document["extensions"][plugin_name]` and keep the hook deterministic so the same inputs produce the same snapshot digest. Hook failures abort the comparison. |
| `run_selector(session, token)` | a run id for an agent API run selector of the plugin's own spelling; raise `SelectorRefused` to answer with a specific error |
| `openapi_tags` | descriptions of the plugin's API tags, shown in the API docs with the platform's |

`name` is lowercase letters, digits and underscores, and must equal the
entry-point name. `requires` names other plugins it builds on (see
[Plugins that build on others](#plugins-that-build-on-others)).

## Measurement jobs

Import a config through `POST /api/v1/configs/import`. Given that config's
ID, the example accepts a request like this at `POST /api/example/measurements`.

```json
{"config_id": 7, "benchmark": "smoke", "node_ids": [4]}
```

Use the public services inside a synchronous session, or pass the operation to
`AsyncSession.run_sync` as the [example routes](../backend/tests/plugins/example/example_plugin/api.py)
do. The caller commits the transaction.

```python
from app.plugin_api import ConfigRecord, create_job, job_out

config = session.get(ConfigRecord, config_id)
if config is None:
    raise ValueError("unknown config")
job = create_job(
    session, config=config, benchmark_slug="smoke", node_ids=[4],
    origin_kind="example", origin_ref=str(principal.user.id), actor=principal.actor,
)
result = job_out(session, job)
```

This minimal example assumes a benchmark with a native verdict. For a
measurement-only benchmark, supply a sealed `benchmark_pin` with the
published evaluation rules. A job without those rules stops before
placement. See [Check one job](guide/runs.md#check-one-job) for the
equivalent API request using a target revision.

Handle `JobRefused` by rolling back the transaction. Read a submitted job at
`GET /api/v1/jobs/{id}`. Before calling `cancel_job(session, job, actor=...)`,
verify the origin and the caller's access. Queued jobs can stop immediately.
The worker handles teardown for a running job.

## The machine queue

The worker serves jobs, allocations and plugin requests in arrival order.
A waiter that cannot fit a machine it
could use holds that machine for the rest of the pass, so a wide request is
not starved by a stream of narrow ones. On a cluster with a fixed NodePort it
holds every machine sharing that port too, so the port also goes in order.
Each waiter keeps a ticket while it waits, issued in `arrival` order the first
time the queue sees it and given up once it is admitted; a waiter's `ident`
must stay the same across passes for it to keep its place.

A plugin joins the queue with `queue_waiters`. Each `QueueWaiter` has an
`arrival` time and a `try_admit(session, blocked, busy)`:
- `blocked` holds the machines older waiters are holding;
- return True once the waiter took what it needed;
- otherwise add to `busy` the machines it could use once they free up, and
  return False.

A plugin holding a machine for pending work reports it through
`reservations`. Other waiters treat a reserved machine as taken.
`busy_reason(session, machine, cards=, share=)` answers "why can't a run of
this width go here right now" from the same accounting, the fixed NodePort
included: a reservation on a machine of the same cluster holds the port.

## Runs in the agent API

A plugin that starts runs for requests of its own describes them with
`run_overlay`: a `RunOverlay` whose every field is optional, and whatever it
says replaces what the platform would build from its own rows. That covers:
- the launch configuration and how the run is named in a comparison;
- where it came from (`source`, plus `origin` details under
  `launch.origin.extensions`);
- the module verdicts and metrics the plugin froze when it harvested the
  result;
- the SLO, quality floors and ranking metric it holds the run to;
- the benchmark's recorded config hash, so a document says when the
  benchmark has `drifted` since;
- the `group` the run belongs to.

The model-catalog export reads three `origin` keys, when a plugin sets them,
to say where the run's config came from: `catalog_tool` (the catalog's
`origins[].tool`, such as `baseline-hub`), `submitted_by` (who submitted it),
and `page_path` (its page in the web UI, linked from the catalog).

Runs of one group compare by the group's rules: two runs of the same group
are comparable whatever else differs, and runs of two groups are not
(`group_differs`). A saved report records the group of the runs it compares,
and `GET /api/agent/v1/reports?group=<slug>` lists by it. A group with a
`page_path` (its page in the web UI, usually a plugin route) is linked from
the report pages.

## Plugins that build on others

A plugin may build on another: list it in `requires`, and the platform loads,
migrates, mounts and ticks it after the one it requires. The plugin may then
import that plugin's own modules and point foreign keys at its tables. A
requirement that `AUTOTUNE_PLUGINS` does not enable, or two plugins that
require each other, stop startup with a message that says which.

Keep the dependency one-way and narrow (one module the other plugin offers
for the purpose), so either can still be removed in the right order.

## Frontend

A plugin's pages live in a folder compiled into the frontend at build time:
copy it to `frontend/src/plugins/installed/<name>/` before `npm run build`.
Its `index.ts` default-exports a `FrontendPlugin`:

```ts
import type { FrontendPlugin } from '@/plugins/api'

const plugin: FrontendPlugin = {
  name: 'example',
  routes: [{ path: '/example', component: () => import('./TicksView.vue') }],
  nav: [{ path: '/example', label: 'example.nav', group: 'top', order: 45 }],
  messages: { en: { example: { nav: 'Example' } }, zh: { example: { nav: '示例' } } },
  slots: { 'account.cards': AccountCard },
}
export default plugin
```

- **`routes`** are added after the app's own. List a literal path before a
  parameter one (`/things/new` before `/things/:id`).
- **`nav`** entries go on the top row (`group: 'top'`) or in the Library menu
  (`'library'`; the old name `'tuning'` still lands there), placed by `order`
  among the app's own entries (10, 20, 30…). A Library entry may add `hint`,
  an i18n key for the line under its label.
- **`messages`** are merged into the app's dictionaries, so `t('example.nav')`
  works anywhere.
- **`slots`** fill the places the app marks with `<PluginSlot>`:
  - `account.cards`: cards on the account page, with props `me` and `reload`;
  - `reports.actions`: buttons in the Reports page's header, and
    `reports.sections`: sections above its list, both with prop `reload`
    (refreshes the list).

A frontend plugin imports from `@/plugins/api` only: the API client, `useI18n`,
`usePoll`, the link and list-filter helpers, the report renderer, and the
building blocks of the platform's own pages, so a plugin's pages look and
behave like them:
- **Lists:** `ListFilters` with `useQueryFilters` and `countOptions`;
- **Loading:** `useFirstLoad` (a page's first load as `loading` and
  `error`, and a table's empty text while it loads), `PageLoading` (a
  spinner, or the error with a retry) and `all` (requests at once, not in a
  row);
- **At a glance:** `FactTile`, `ConfigChips`, `FlagChips`, the status
  helpers (`runStatus`, `runLabel`, `isLive`, `failureLabel`);
- **Forms:** `InfoHint`;
- **Runs and results:** `RunList` (a job's runs, or an old campaign's;
  `CampaignRuns` is the same component under its old name), `RunDrawer`
  (one run: launch, results, error, and its log as it grows), `LogDialog`,
  `CatalogExportDialog`;
- **Links:** `LinkButton`, `BackLink`.

Keep a plugin's forms to what most people change, and put the rest under an
**Advanced** section (an `el-collapse`), as the platform's own forms do.

CI builds the frontend with `backend/tests/plugins/example/frontend`
installed on every change.

## Turning one on

Installed is not enabled: set `AUTOTUNE_PLUGINS` to a comma-separated list of
names. With the Helm chart:

```yaml
extraEnv:
  - {name: AUTOTUNE_PLUGINS, value: example}
```

A listed plugin that is not installed, does not load, or was written for
another plugin API version stops the API, the worker and the migrate job at
startup, with a message that says which.

To put a plugin into the image, build on top of the platform's:

```dockerfile
FROM docker.io/4pdosc/llm-autotune-backend:0.5.0-rc.1
COPY my-plugin /plugins/my-plugin
RUN uv pip install --python /app/.venv/bin/python /plugins/my-plugin
```

The API, worker and migrate job all run from this one image, so all three
get the plugin.

## What a plugin may touch

`app.plugin_api` and nothing else. Every other module in `app` is private to
the platform and can change in any release. It offers:
- **the hooks** and their types;
- **jobs** with `create_job`, `cancel_job`, `job_out`, `job_runs` and `job_measurement_of`
- **the platform's tables** including `ConfigRecord`, `Job`, `Workspace`, `Run`,
  `Result`, `Machine`, `Event` and `User`
- **users, sessions, settings and secrets**: the login dependencies, the
  database sessions, `get_settings`, `encrypt_secret` / `decrypt_secret`;
- **machines and the queue**: lease and availability checks
  (`machine_warnings`, and `preflight.lease_check` to show one), `busy_reason`,
  `reservations_on`, the queue keys, `preflight`;
- **engines and configs** including
  `cards_used`, `LaunchConfig`, `parse_launch_command`, the flag helpers;
- **recipes**: `Recipe`, `parse_recipe`, `recipe_problems`, `recipe_shape`;
- **measuring**: objectives (`direction`, `target_metric`, `sort_key`),
  `summary_of`, `Gate`, `scenarios`, `LLMBenchClient`, dataset pinning;
- **the agent API's run documents**: `load_run`, the document parts and
  their schemas.

With it come three rules:
- **The platform's tables are read-only to a plugin.** It reads them freely
  and changes them only through the services above: work it needs run is a
  job, and what it wants on the record goes through
  `record_event`.
- **A plugin's own tables point at the platform's only by primary key** (see
  [Data](#data)).
- **A plugin imports another plugin only if it `requires` it.**

The example's `pyproject.toml` enforces this with ruff's `banned-api`. Copy
that section into yours, so an import from anywhere else fails your own lint.

`PLUGIN_API_VERSION` changes only when a change would break a plugin written
for the previous version. Additions don't change it. Each such change is
listed under "Plugin API" in the [CHANGELOG](../CHANGELOG.md), and a hook
being replaced keeps working for one release first.

## Data

- **Separate metadata.** A plugin's tables live on its own SQLAlchemy
  metadata (its own `DeclarativeBase`), never on the platform's.
- **Separate migration history.** The plugin has its own Alembic directory,
  whose `env.py` is one call:

  ```python
  from app.plugin_api import migration_env
  from example_plugin.models import Base

  migration_env(Base.metadata, "example")
  ```

  Its revisions are recorded in `alembic_version_<name>`, so the platform's
  history and each plugin's advance independently, and each history's
  `alembic check` compares only its own tables.
- **Data about a platform row goes in a side table.** Key the table by the
  platform row's primary key (`ForeignKey(Job.id)`). Never add a column
  to a platform table.
- **Foreign keys point only at primary keys** of the platform's tables. The
  platform treats changing those as a breaking change.

## Testing a plugin

- **The platform's CI** installs the example plugin and runs it against every
  change to the platform, with Postgres. A change that would break a plugin
  fails there first.
- **Your own CI** should do the same against the platform version you
  deploy, and preferably also against `main`, to hear about a coming change
  before a release.
