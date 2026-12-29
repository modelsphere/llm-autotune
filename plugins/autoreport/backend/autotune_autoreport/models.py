"""Report jobs, and the LLM they are written with.

On the plugin's own metadata (`AutoreportBase`, `alembic_version_autoreport`).
A job names runs, not reports: the reports it saves are the platform's own
(`agent_reports`), and deleting one never needs this plugin's permission.
"""

from datetime import datetime

from app.plugin_api import JsonType as JsonCol
from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class AutoreportBase(DeclarativeBase):
    pass


class ReportJob(AutoreportBase):
    """One report, written in both languages, from start to saved.

    `log` keeps every step as it happened — the outline, each prompt exactly
    as sent, each answer exactly as received, and what the checks found — so a
    prompt can be tuned from what the model actually did, not from a guess.
    """

    __tablename__ = "autoreport_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # queued | running | done | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # Where the runs came from: {"kind": "runs"} or {"kind": "track", "slug": …}.
    source: Mapped[dict] = mapped_column(JsonCol, default=dict)
    baseline_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt_run_ids: Mapped[list] = mapped_column(JsonCol, default=list)
    labels: Mapped[list] = mapped_column(JsonCol, default=list)
    # Which languages to write, in order; the first is the original.
    langs: Mapped[list] = mapped_column(JsonCol, default=list)
    # The report's shape: each scenario's kind, the quality keys, and why a
    # report is refused when the benchmark has a module no outline covers.
    shape: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # What is happening now, in a few words, for the page.
    step: Mapped[str] = mapped_column(String(255), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    # {"en": report id, "zh": report id}
    report_ids: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # The LLM it was written with (url and model, never the key).
    llm: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # [{at, step, lang, round, ...}] — see the class docstring.
    log: Mapped[list] = mapped_column(JsonCol, default=list)
    usage: Mapped[dict] = mapped_column(JsonCol, default=dict)

    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_name: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LLMSettings(AutoreportBase):
    """The one LLM reports are written with: any OpenAI-compatible endpoint.

    One row (id 1). Set by an admin on the page, so a key can be tried without
    a redeploy; the AUTOTUNE_AUTOREPORT_LLM_* environment fills whatever the
    row leaves empty. `base_url` "mock" writes reports from the facts alone,
    with no model, to exercise everything around the model.
    """

    __tablename__ = "autoreport_llm_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    base_url: Mapped[str] = mapped_column(String(512), default="")
    model: Mapped[str] = mapped_column(String(255), default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    # None = not sent: the model's own default (reasoning models often accept
    # no other, and some refuse the field).
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    # The whole answer, reasoning included. 0 = not sent.
    max_tokens: Mapped[int] = mapped_column(Integer, default=64000)
    # Ask for `response_format: json_object`. Off for servers that refuse it.
    json_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=900)
    # How many times a language's answer goes back to the model with what the
    # checks found, before the job fails.
    fix_rounds: Mapped[int] = mapped_column(Integer, default=3)
    # Extra request fields merged into every call ({"top_p": 0.9, …}).
    extra_body: Mapped[dict] = mapped_column(JsonCol, default=dict)
    updated_by_name: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
