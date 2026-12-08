from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


def validate_attempt_run_ids(attempts: list[int]) -> None:
    if len(attempts) != len(set(attempts)):
        raise ValueError("attempt run IDs must be unique")


def validate_label_count(labels: list[str], attempt_count: int) -> None:
    config_count = 1 + attempt_count
    if len(labels) > config_count:
        raise ValueError(f"at most {config_count} configuration labels may be supplied")


class JobIn(BaseModel):
    """What to write a report about: a Hub track (its confirmed baseline
    against its best entry), or runs named outright."""

    track: str = ""
    force: bool = False
    baseline_run_id: int | None = None
    attempt_run_ids: list[int] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    langs: list[Literal["en", "zh"]] = Field(default_factory=lambda: ["en", "zh"])

    @model_validator(mode="after")
    def _one_source(self) -> JobIn:
        if bool(self.track) == bool(self.baseline_run_id):
            raise ValueError("give a track, or a baseline run and attempt runs — one of the two")
        if self.track and self.force:
            raise ValueError("select runs explicitly to record an incomparable comparison")
        if self.baseline_run_id and not self.attempt_run_ids:
            raise ValueError("name at least one attempt run")
        validate_attempt_run_ids(self.attempt_run_ids)
        # Track reports compare the baseline with one selected attempt.
        validate_label_count(self.labels, 1 if self.track else len(self.attempt_run_ids))
        if not self.langs or len(set(self.langs)) != len(self.langs):
            raise ValueError("langs: en, zh, or both, each once")
        return self


class JobSummary(BaseModel):
    id: int
    status: str
    source: dict[str, Any]
    baseline_run_id: int | None = None
    attempt_run_ids: list[int] = Field(default_factory=list)
    langs: list[str] = Field(default_factory=list)
    step: str = ""
    error: str = ""
    report_ids: dict[str, int] = Field(default_factory=dict)
    llm: dict[str, Any] = Field(default_factory=dict)
    usage: dict[str, int] = Field(default_factory=dict)
    shape: dict[str, Any] = Field(default_factory=dict)
    created_by_name: str = ""
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class JobDetail(JobSummary):
    labels: list[str] = Field(default_factory=list)
    log: list[dict[str, Any]] = Field(default_factory=list)


class PreviewLang(BaseModel):
    lang: str
    title: str
    skeleton: str
    messages: list[dict[str, str]]


class PreviewOut(BaseModel):
    baseline_run_id: int
    attempt_run_ids: list[int]
    why: str = ""
    shape: dict[str, Any]
    languages: list[PreviewLang] = Field(default_factory=list)


class LLMSettingsOut(BaseModel):
    base_url: str = ""
    model: str = ""
    has_api_key: bool = False
    temperature: float | None = None
    max_tokens: int = 64000
    json_mode: bool = True
    timeout_seconds: int = 900
    fix_rounds: int = 3
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # What the environment provides when a field above is empty.
    env_base_url: str = ""
    env_model: str = ""
    env_has_api_key: bool = False
    # The endpoint chosen for report writing in the platform's Settings: when
    # set, it is where the model is, and the three fields above are unused.
    endpoint_name: str = ""
    endpoint_base_url: str = ""
    endpoint_model: str = ""
    updated_by_name: str = ""
    updated_at: datetime | None = None


class LLMSettingsIn(BaseModel):
    base_url: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=255)
    # None keeps the stored key; "" clears it.
    api_key: str | None = None
    # None: not sent, the model's default.
    temperature: float | None = Field(default=None, ge=0, le=2)
    # 0: not sent. Reasoning included, so leave room for the thinking.
    max_tokens: int = Field(default=64000, ge=0, le=1_000_000)
    json_mode: bool = True
    timeout_seconds: int = Field(default=900, ge=10, le=7200)
    fix_rounds: int = Field(default=3, ge=0, le=10)
    extra_body: dict[str, Any] = Field(default_factory=dict)


class LLMTestOut(BaseModel):
    ok: bool
    model: str = ""
    seconds: float = 0
    reply: str = ""
    error: str = ""
