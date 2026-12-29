"""The admin Settings page: external platforms' addresses, LLM endpoints,
agent hosting registration envelope, and Arena site-wide defaults."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app import DEFAULT_MOCK_IMAGE


class AboutOut(BaseModel):
    version: str
    git_sha: str | None
    dist_sha: str | None
    image_tag: str | None


class UrlRewrite(BaseModel):
    """One catalog link rule: a link starting with `from` gets `to` in its
    place. Both are http(s) prefixes."""

    from_: str = Field(alias="from", min_length=1, max_length=512)
    to: str = Field(min_length=1, max_length=512)
    model_config = ConfigDict(populate_by_name=True)


class IntegrationsSettingsOut(BaseModel):
    victorialogs_url: str = ""
    victorialogs_install: str = ""
    catalog_url: str = ""
    catalog_index_install: str = ""
    catalog_index_url: str = ""
    catalog_has_token: bool = False
    catalog_writable: bool = False
    catalog_repo: str = ""
    catalog_repo_has_token: bool = False
    catalog_url_rewrites: list[UrlRewrite] = Field(default_factory=list)


class LlmCategorySettingsOut(BaseModel):
    reports_llm_endpoint_id: int | None = None


class AgentHostingSettingsOut(BaseModel):
    cluster: int | None = None
    namespace: str = ""
    llm_endpoint: int | None = None
    api_url: str = ""
    node_selector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list)
    storage_class: str = ""
    volume_gi: int = 10
    # Global registration constraints enforced on POST /api/v1/agents
    allow_self_service_registration: bool = True
    max_containers_per_agent: int = 4
    max_container_memory_gi: float = 8.0
    max_container_cpu_cores: float = 4.0
    max_pod_memory_gi: float = 16.0
    max_pod_cpu_cores: float = 8.0
    allowed_image_registries: list[str] = Field(default_factory=list)
    require_digest_pin: bool = False
    max_agent_kinds_per_user: int = 5
    max_versions_per_kind: int = 10


class AgentHostingSettingsIn(BaseModel):
    cluster: int | None = None
    namespace: str | None = None
    llm_endpoint: int | None = None
    clear_llm_endpoint: bool = False
    api_url: str | None = None
    node_selector: dict[str, str] | None = None
    tolerations: list[dict[str, Any]] | None = None
    storage_class: str | None = None
    volume_gi: int | None = Field(default=None, ge=1, le=500)
    allow_self_service_registration: bool | None = None
    max_containers_per_agent: int | None = Field(default=None, ge=1, le=16)
    max_container_memory_gi: float | None = Field(default=None, gt=0, le=256)
    max_container_cpu_cores: float | None = Field(default=None, gt=0, le=64)
    max_pod_memory_gi: float | None = Field(default=None, gt=0, le=512)
    max_pod_cpu_cores: float | None = Field(default=None, gt=0, le=128)
    allowed_image_registries: list[str] | None = None
    require_digest_pin: bool | None = None
    max_agent_kinds_per_user: int | None = Field(default=None, ge=1)
    max_versions_per_kind: int | None = Field(default=None, ge=1)


class ArenaSettingsOut(BaseModel):
    smoke_check_image: str = DEFAULT_MOCK_IMAGE
    max_enrollments_per_user: int = 3
    max_concurrent_per_user: int = 2
    smoke_check_timeout_minutes: int = 10
    smoke_check_max_concurrent: int = 2
    default_max_concurrent_runs: int = 4
    default_max_concurrent_per_agent: int = 2


class ArenaSettingsIn(BaseModel):
    smoke_check_image: str | None = Field(default=None, min_length=1, max_length=512)
    max_enrollments_per_user: int | None = Field(default=None, ge=1)
    max_concurrent_per_user: int | None = Field(default=None, ge=1)
    smoke_check_timeout_minutes: int | None = Field(default=None, ge=1, le=120)
    smoke_check_max_concurrent: int | None = Field(default=None, ge=1, le=32)
    default_max_concurrent_runs: int | None = Field(default=None, ge=1, le=100)
    default_max_concurrent_per_agent: int | None = Field(default=None, ge=1, le=50)


class SettingsCategoriesOut(BaseModel):
    integrations: IntegrationsSettingsOut
    llm: LlmCategorySettingsOut
    agent_hosting: AgentHostingSettingsOut
    arena: ArenaSettingsOut


class SettingsOut(BaseModel):
    # What is set here ("" when nothing is), and what the install's env says,
    # which applies while nothing is set.
    victorialogs_url: str = ""
    victorialogs_install: str = ""
    catalog_url: str = ""
    catalog_index_install: str = ""
    # The index the catalog export reads: <catalog_url>/index-v2.json, or the
    # install's catalogIndexUrl.
    catalog_index_url: str = ""
    catalog_has_token: bool = False
    # Whether "Publish to catalog" can work: a catalog server and its key.
    catalog_writable: bool = False
    reports_llm_endpoint_id: int | None = None
    # Where a hand-off opens merge requests (GitLab).
    catalog_repo: str = ""
    catalog_repo_has_token: bool = False
    # How the catalog export rewrites this platform's links, in order.
    catalog_url_rewrites: list[UrlRewrite] = Field(default_factory=list)
    # Structured categorized view for the refined admin Settings page.
    categories: SettingsCategoriesOut | None = None


class SettingsIn(BaseModel):
    """Only what is sent changes. A URL of "" goes back to the install's
    value; a token of "" clears it, and an absent one keeps it."""

    victorialogs_url: str | None = None
    catalog_url: str | None = None
    catalog_token: str | None = None
    catalog_repo: str | None = None
    catalog_repo_token: str | None = None
    # The whole list, replacing the saved one; [] clears it.
    catalog_url_rewrites: list[UrlRewrite] | None = Field(default=None, max_length=50)
    reports_llm_endpoint_id: int | None = None
    # Set reports_llm_endpoint_id to null (no endpoint) rather than leave it.
    clear_reports_llm_endpoint: bool = False
    agent_hosting: AgentHostingSettingsIn | None = None
    arena: ArenaSettingsIn | None = None


class CheckIn(BaseModel):
    # victorialogs | catalog. The URL to check; empty checks the saved one.
    target: str = Field(pattern="^(victorialogs|catalog)$")
    url: str = ""
    # For the catalog: a key to try instead of the saved one.
    token: str = ""


class CheckOut(BaseModel):
    ok: bool
    url: str
    # One line a person can act on.
    message: str
    # The catalog: whether its server takes writes, and whether the key did.
    writable: bool | None = None
    token_ok: bool | None = None
    models: int | None = None


class LlmEndpointIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    # OpenAI-compatible or Anthropic-compatible base URL.
    base_url: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=255)
    # Write-only. None (or absent) keeps the stored key; "" clears it.
    api_key: str | None = None
    # 3-part pricing per 1M tokens (nullable = unpriced).
    input_price_per_1m: float | None = Field(default=None, ge=0)
    cached_input_price_per_1m: float | None = Field(default=None, ge=0)
    output_price_per_1m: float | None = Field(default=None, ge=0)
    currency: str = Field(default="USD", min_length=1, max_length=8)


class LlmEndpointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    description: str = ""
    base_url: str
    model: str
    has_api_key: bool = False
    input_price_per_1m: float | None = None
    cached_input_price_per_1m: float | None = None
    output_price_per_1m: float | None = None
    currency: str = "USD"
    # What uses it: "reports", and the policies' names.
    used_by: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class LlmTestOut(BaseModel):
    ok: bool
    message: str
    seconds: float | None = None
    # The model's reply, cut short; for "it answered", not for content.
    reply: str = ""
