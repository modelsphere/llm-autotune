"""model-catalog export: request and response."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class CatalogVariantIn(BaseModel):
    """One config to publish as a variant: a measured run (a campaign's
    baseline, its winner, or any other run with a benchmark result), or a
    config from the shared record (/api/v1/configs), published with the
    evidence of the run behind its newest feasible measurement (on
    `benchmark_hash`, when given). Exactly one of the two."""

    run_id: int | None = None
    config_id: int | None = None
    benchmark_hash: str = ""
    role: str = ""  # baseline | optimized | ""
    # A human name for the provenance lines; the campaign's name and the run
    # id when empty.
    label: str = ""
    id: str = ""  # variant id; derived (<engine>-<parallelism>-<card>-<role>) when empty
    description: str = ""  # derived from the measurement when empty
    # requires.gpuProduct names as the catalog spells them (NVIDIA-H100-80GB-HBM3,
    # Ascend-910B4); empty = the known names of the card the run measured. An
    # error for a variant with requires.gpus 0, which the catalog refuses it on.
    gpu_product: list[str] = Field(default_factory=list)
    nodes: int | None = None  # pods per group; 1 when empty
    # The tag to publish when the run's image was named by digest alone.
    image_tag: str = ""
    # The catalog already publishes this config as this variant: its file is
    # not written again, and the export names it (a tuning entry's baseline,
    # an origin's "from") at its published version. An error when the catalog
    # has no such variant.
    published_as: str = ""

    @model_validator(mode="after")
    def _one_source(self) -> CatalogVariantIn:
        if (self.run_id is None) == (self.config_id is None):
            raise ValueError("give exactly one of run_id and config_id")
        return self


class CatalogExportRequest(BaseModel):
    variants: list[CatalogVariantIn] = Field(min_length=1)
    # The catalog's name for the model. A model the catalog already has keeps
    # its own; for a new one, empty = derived from the served model name.
    name: str = ""
    served_name: str = ""
    chart_version: str = ""  # empty = the engine's minimum, as a range
    default_variant: str = ""
    include_env: bool = True
    include_volumes: bool = False
    # Empty = 90 minutes, raised to 3x the measured load when that is longer.
    startup_minutes: int | None = Field(default=None, ge=1, le=240)
    # gpuProduct names for every variant without its own (not applied to one
    # with requires.gpus 0); empty = the known names of each variant's card.
    gpu_product: list[str] = Field(default_factory=list)
    # metadata.yaml for a model new to the catalog. source.hf is required then:
    # every site finds the weights by it.
    hf: str = ""
    hf_revision: str = ""
    display_name: str = ""
    description: str = ""
    family: str = ""
    tags: list[str] = Field(default_factory=list)
    license: str = ""
    homepage: str = ""
    # A saved perf report (either language) to ship next to the files. It must
    # compare exactly the runs being exported; a tuning result needs one.
    report_id: int | None = None
    # Look the model up in the published catalog (catalog_index_url).
    use_catalog: bool = True
    # Env var name -> recipe | site | secret | platform, for this export only;
    # PUT /catalog-export/env-categories/{name} settles one for every export.
    env_categories: dict[str, str] = Field(default_factory=dict)


class CatalogFileOut(BaseModel):
    path: str
    kind: str  # variant | metadata | report | validation
    text: str


class CatalogInputOut(BaseModel):
    """One env var or mount of the measured run, and what the export did."""

    kind: str  # env | mount
    name: str  # the env var, or the mount's path in the container
    value: str  # the env value, or the host path
    category: (
        str  # recipe | site | secret | platform | unknown | weights | model | config | scratch
    )
    action: str  # kept | left out | emptyDir | moved
    reason: str


class CatalogVariantOut(BaseModel):
    id: str
    version: str
    role: str
    status: str  # new | updated | unchanged
    path: str
    inputs: list[CatalogInputOut] = Field(default_factory=list)
    # A tuned variant's result: recorded | no_report (recorded, no report to link) |
    # no_baseline (not recorded); "" otherwise.
    tuning: str = ""
    uplift: float | None = None
    # The card type the run measured, and the gpuProduct names written ([]
    # when none are: an unknown card, or requires.gpus 0).
    gpu_type: str = ""
    gpu_product: list[str] = Field(default_factory=list)


class EnvCategoryIn(BaseModel):
    category: Literal["recipe", "site", "secret", "platform"]


class EnvCategoryOut(BaseModel):
    name: str
    category: str
    set_by: str = ""


class CatalogExportOut(BaseModel):
    """The files to add under the catalog's models/<name>/, and what the form
    should show for fields the caller left empty."""

    name: str
    # The catalog already has this model: its metadata is updated, not created.
    existing: bool = False
    # found | new | unreachable: what the catalog's index said about the model.
    catalog: str = "new"
    variants: list[CatalogVariantOut] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    files: list[CatalogFileOut] = Field(default_factory=list)
    # Every card type the platform knows a catalog name for, and its
    # gpuProduct names: the choices for a gpuProduct field.
    gpu_products: dict[str, list[str]] = Field(default_factory=dict)
    # What someone should look at before publishing.
    warnings: list[str] = Field(default_factory=list)
    # What the export did that needs no action.
    details: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    valid: bool
    # Where each variant came from, for the pull request description.
    provenance: list[str] = Field(default_factory=list)
    # A source.hf read off the weights path, to confirm; never written.
    hf_suggestion: str = ""
    # Where the perf report came from: "saved:<report id>"; "" when none ships.
    report_source: str = ""
    hf: str = ""
    # A catalog server and its write key are set (Settings), so the form
    # offers Publish to catalog next to the download.
    catalog_writable: bool = False
    catalog_url: str = ""
    display_name: str = ""
    description: str = ""
    family: str = ""
    tags: list[str] = Field(default_factory=list)


class CatalogPublishRequest(CatalogExportRequest):
    # True: check every write and commit nothing (what the form shows first).
    dry_run: bool = True
    # The commit message; the server's default names the file and version.
    message: str = ""


class CatalogWriteOut(BaseModel):
    path: str
    action: str  # add_model | add | replace | metadata
    status: str  # ok | unchanged | failed
    commit: str | None = None
    version: str = ""
    digest: str = ""
    message: str = ""


class CatalogPublishOut(BaseModel):
    url: str
    dry_run: bool
    ok: bool
    writes: list[CatalogWriteOut] = Field(default_factory=list)
    message: str = ""
    # The export as published: without a report, so with no tuning entry.
    export: CatalogExportOut | None = None


_DIGEST = r"^sha256:[0-9a-f]{64}$"


class RecipeOutputIn(BaseModel):
    """A recipe saved to the catalog from a measured run, to record (#146).
    `campaign_id`, when given, must be the run's campaign; a run a job
    measured has none."""

    campaign_id: int | None = None
    run_id: int
    catalog: str = Field(min_length=1, max_length=128)  # its name to the caller
    model: str = Field(min_length=1, max_length=256)
    variant: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=64)
    digest: str = Field(pattern=_DIGEST)


class RecipeOutputOut(BaseModel):
    campaign_id: int | None
    job_id: int | None = None
    run_id: int
    candidate_id: int | None
    catalog: str
    catalog_url: str
    model: str
    variant: str
    version: str
    digest: str
    created_by: str = ""
    created_at: datetime | None = None
