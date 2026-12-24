"""Configuration models and YAML/env loaders for AutoBoss."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


class JobConfig(BaseModel):
    id: str
    title: str
    city: str = ""
    salary_range_k: tuple[float, float] = (20.0, 40.0)
    experience_years: tuple[float, float] = (3.0, 10.0)
    education_min: str = "本科"
    jd_summary: str = ""

    @field_validator("salary_range_k", "experience_years")
    @classmethod
    def _validate_range(cls, value: tuple[float, float]) -> tuple[float, float]:
        if value[0] > value[1]:
            raise ValueError(f"Range minimum {value[0]} cannot exceed maximum {value[1]}")
        return value


class SearchConfig(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    cities: list[str] = Field(default_factory=list)
    max_cities_per_run: int = Field(default=2, ge=1, le=6)
    max_pages_per_keyword: int = Field(default=3, ge=1, le=20)
    max_new_candidates_per_run: int = Field(default=150, ge=1, le=1000)
    dedup_cooldown_days: int = Field(default=30, ge=0, le=365)

    @model_validator(mode="after")
    def _validate_cities(self) -> SearchConfig:
        unique_cities = list(dict.fromkeys(c.strip() for c in self.cities if c.strip()))
        self.cities = unique_cities
        if len(unique_cities) > self.max_cities_per_run:
            raise ValueError(
                f"Configured {len(unique_cities)} cities exceeds max_cities_per_run="
                f"{self.max_cities_per_run}; split multi-city scans across sessions/days."
            )
        return self


class FilterL1Config(BaseModel):
    max_expected_salary_k: float | None = None
    min_expected_salary_k: float | None = None
    min_years: float | None = None
    max_years: float | None = None
    max_age: int | None = None
    min_education: str | None = None
    exclude_active_status: list[str] = Field(default_factory=list)
    exclude_already_contacted: bool = True
    exclude_companies_contains: list[str] = Field(default_factory=list)
    required_any_keywords: list[str] = Field(default_factory=list)


class ScoringRubricConfig(BaseModel):
    must_have: list[str] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    l2_pass_threshold: float = Field(default=72.0, ge=0.0, le=100.0)
    l3_top_k: int = Field(default=15, ge=1, le=100)


class RateLimitConfig(BaseModel):
    scroll_delay_sec: tuple[float, float] = (4.0, 9.0)
    keyword_cooldown_sec: tuple[float, float] = (25.0, 55.0)
    detail_view_delay_sec: tuple[float, float] = (8.0, 18.0)
    greet_delay_sec: tuple[float, float] = (10.0, 22.0)
    batch_rest_every: int = Field(default=12, ge=0, le=100)
    batch_rest_delay_sec: tuple[float, float] = (120.0, 240.0)
    hourly_max_searches: int = Field(default=12, ge=1, le=60)
    daily_max_searches: int = Field(default=35, ge=1, le=200)
    daily_max_detail_views: int = Field(default=40, ge=1, le=200)
    daily_max_greetings: int = Field(default=20, ge=1, le=100)
    risk_cooldown_hours: float = Field(default=24.0, ge=0.0, le=168.0)
    quota_scope: Literal["account", "job"] = "account"

    @field_validator(
        "scroll_delay_sec",
        "keyword_cooldown_sec",
        "detail_view_delay_sec",
        "greet_delay_sec",
        "batch_rest_delay_sec",
    )
    @classmethod
    def _validate_delay(cls, value: tuple[float, float]) -> tuple[float, float]:
        if value[0] < 0 or value[1] < value[0]:
            raise ValueError(f"Invalid delay range: {value}")
        return value


class ProfileConfig(BaseModel):
    """Per-job recruitment profile loaded from profile.yaml."""

    job: JobConfig
    search: SearchConfig = Field(default_factory=SearchConfig)
    filter_l1: FilterL1Config = Field(default_factory=FilterL1Config)
    scoring_rubric: ScoringRubricConfig = Field(default_factory=ScoringRubricConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)

    def profile_hash(self) -> str:
        canonical = self.model_dump_json()
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


class CDPSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=9222, ge=1024, le=65535)
    chrome_path: str | None = None
    user_data_dir: str = "data/chrome_profile"
    account_id: str = "default"
    connect_timeout_sec: float = 15.0
    request_timeout_sec: float = 30.0
    boss_recruiter_url: str = "https://www.zhipin.com/web/chat/recommend"
    boss_search_url: str = "https://www.zhipin.com/web/chat/search"
    boss_market_url: str = "https://www.zhipin.com/web/geek/job"

    @field_validator("account_id")
    @classmethod
    def _validate_account_id(cls, value: str) -> str:
        cleaned = (value or "").strip() or "default"
        if not _ACCOUNT_ID_RE.fullmatch(cleaned):
            raise ValueError(
                f"Invalid account_id '{value}': use 1-48 ASCII letters, digits, '_' or '-'."
            )
        return cleaned

    def resolved_user_data_dir(self) -> str:
        """Return an isolated browser profile path per named account."""
        if self.account_id == "default":
            return self.user_data_dir
        base = Path(self.user_data_dir)
        suffix = f"_{self.account_id}"
        if base.name.endswith(suffix):
            return str(base)
        return str(base.with_name(base.name + suffix))


class LLMSettings(BaseModel):
    provider: str = "openai_compat"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model_l2: str = "gpt-4o-mini"
    model_l3: str = "gpt-4o"
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    timeout_sec: float = 60.0
    max_retries: int = Field(default=2, ge=0, le=5)
    l2_concurrency: int = Field(default=4, ge=1, le=20)
    l2_batch_size: int = Field(default=1, ge=1, le=20)


class PrivacySettings(BaseModel):
    mask_pii_before_llm: bool = True
    retention_days: int = Field(default=14, ge=1, le=365)


class StorageSettings(BaseModel):
    db_path: str = "data/autoboss.db"
    raw_dir: str = "data/raw"
    screenshots_dir: str = "data/screenshots"
    reports_dir: str = "data/reports"


class NotifierSettings(BaseModel):
    webhook_url: str = ""
    webhook_type: str = "generic"


class AppSettings(BaseModel):
    """Global application settings loaded from settings.yaml + environment variables."""

    cdp: CDPSettings = Field(default_factory=CDPSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    privacy: PrivacySettings = Field(default_factory=PrivacySettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    notifier: NotifierSettings = Field(default_factory=NotifierSettings)


def _read_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}, got {type(raw).__name__}")
    return raw


def _load_dotenv_into_env(dotenv_path: Path | None = None) -> None:
    """Minimal .env reader (does not overwrite existing OS environment variables)."""
    path = dotenv_path or Path(".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_profile(path: str | Path) -> ProfileConfig:
    """Load and validate a job ProfileConfig from YAML."""
    data = _read_yaml_dict(Path(path))
    return ProfileConfig.model_validate(data)


def load_settings(
    path: str | Path | None = None,
    *,
    dotenv_path: Path | None = None,
) -> AppSettings:
    """Load AppSettings from YAML (optional) with environment variable overrides."""
    _load_dotenv_into_env(dotenv_path)
    data: dict[str, Any] = {}
    if path is not None:
        cfg_path = Path(path)
        if cfg_path.exists():
            data = _read_yaml_dict(cfg_path)
    settings = AppSettings.model_validate(data)

    # Apply environment overrides
    if env_val := os.environ.get("AUTOBOSS_LLM_PROVIDER"):
        settings.llm.provider = env_val
    if env_val := os.environ.get("AUTOBOSS_LLM_BASE_URL"):
        settings.llm.base_url = env_val
    api_key = (
        os.environ.get("AUTOBOSS_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
    )
    if api_key:
        settings.llm.api_key = api_key
    if env_val := os.environ.get("AUTOBOSS_LLM_MODEL_L2"):
        settings.llm.model_l2 = env_val
    if env_val := os.environ.get("AUTOBOSS_LLM_MODEL_L3"):
        settings.llm.model_l3 = env_val
    if env_val := os.environ.get("AUTOBOSS_CDP_HOST"):
        settings.cdp.host = env_val
    if env_val := os.environ.get("AUTOBOSS_CDP_PORT"):
        settings.cdp.port = int(env_val)
    if env_val := os.environ.get("AUTOBOSS_CDP_ACCOUNT_ID"):
        settings.cdp.account_id = CDPSettings._validate_account_id(env_val)
    if env_val := os.environ.get("AUTOBOSS_CHROME_PATH"):
        settings.cdp.chrome_path = env_val
    if env_val := os.environ.get("AUTOBOSS_DB_PATH"):
        settings.storage.db_path = env_val
    if env_val := os.environ.get("AUTOBOSS_WEBHOOK_URL"):
        settings.notifier.webhook_url = env_val
    if env_val := os.environ.get("AUTOBOSS_WEBHOOK_TYPE"):
        settings.notifier.webhook_type = env_val

    return settings
