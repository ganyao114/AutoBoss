"""AutoBoss terminal interface."""

import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from autoboss.cdp import launch_browser
from autoboss.config import load_profile, load_settings
from autoboss.pipeline import (
    PipelineResult,
    check_environment,
    clear_risk_lock,
    export_existing_reports,
    greet_approved_candidates,
    open_repository,
    pipeline_status,
    run_market_calibration,
    run_screening_pipeline,
    update_review_decisions,
)

app = typer.Typer(
    name="autoboss", help="AutoBoss AI resume sourcing & screening CLI", no_args_is_help=True
)
console = Console()
Settings = Annotated[Path, typer.Option("--settings")]
Profile = Annotated[Path, typer.Option("--profile", exists=True, dir_okay=False)]
OptionalProfile = Annotated[Path | None, typer.Option("--profile", exists=True, dir_okay=False)]
DEFAULT = Path("config/settings.yaml")


def _table(title: str, data: dict):
    table = Table("Metric", "Value", title=title)
    for key, value in data.items():
        table.add_row(key, str(value))
    console.print(table)


def _summary(result: PipelineResult):
    _table(f"Screening funnel - {result.run.status}", result.run.stats.model_dump())
    for path in (result.markdown_report_path, result.csv_report_path):
        if path:
            typer.echo(path)


@app.command()
def setup_chrome(settings: Settings = DEFAULT, url: str | None = None):
    """Launch a debug-enabled browser for manual login."""
    process = launch_browser(load_settings(settings).cdp, url)
    typer.echo(f"Browser PID {process.pid}")


@app.command()
def check(settings: Settings = DEFAULT, profile: OptionalProfile = None, json_output: bool = False):
    """Check browser, recruiter tab, model configuration and storage."""
    data = asyncio.run(
        check_environment(load_settings(settings), load_profile(profile) if profile else None)
    )
    if json_output:
        typer.echo(json.dumps(data, ensure_ascii=False))
    else:
        _table("Environment", data)


@app.command()
def run(
    profile: Profile,
    settings: Settings = DEFAULT,
    mode: Annotated[Literal["boss", "local", "demo"], typer.Option()] = "boss",
    local_dir: Path | None = None,
    mock_llm: bool = False,
    resume: bool = False,
    skip_l3: bool = False,
    no_reports: bool = typer.Option(False, "--no-reports"),
    no_notify: bool = typer.Option(False, "--no-notify"),
):
    """Collect and screen resumes."""
    if mode == "local" and local_dir is None:
        raise typer.BadParameter("--local-dir is required for local mode")
    _summary(
        asyncio.run(
            run_screening_pipeline(
                load_profile(profile),
                load_settings(settings),
                mode=mode,
                local_dir=local_dir,
                use_mock_llm=mock_llm,
                resume=resume,
                skip_l3=skip_l3,
                export_reports=not no_reports,
                notify=not no_notify,
                profile_yaml=profile.read_text(encoding="utf-8"),
            )
        )
    )


@app.command()
def demo_run(
    profile: Profile = Path("config/profile.example.yaml"),
    settings: Settings = Path("config/settings.example.yaml"),
    output_dir: Path | None = None,
):
    """Run the offline sample with mock models and no webhook."""
    cfg = load_settings(settings)
    output_dir = output_dir or Path("data/demo")
    cfg.storage.db_path = str(output_dir / "autoboss.db")
    cfg.storage.reports_dir = str(output_dir / "reports")
    cfg.storage.screenshots_dir = str(output_dir / "screenshots")
    cfg.storage.raw_dir = str(output_dir / "raw")
    _summary(
        asyncio.run(
            run_screening_pipeline(
                load_profile(profile),
                cfg,
                mode="demo",
                use_mock_llm=True,
                notify=False,
                profile_yaml=profile.read_text(encoding="utf-8"),
            )
        )
    )


@app.command()
def market_scan(
    keyword: str = typer.Option(...),
    city: str = typer.Option(...),
    pages: int = typer.Option(3, min=1),
    profile: OptionalProfile = None,
    settings: Settings = DEFAULT,
    demo: bool = False,
):
    """Show market salary percentiles, skills and profile suggestions."""
    result = asyncio.run(
        run_market_calibration(
            keyword,
            city,
            load_settings(settings),
            profile=load_profile(profile) if profile else None,
            pages=pages,
            demo=demo,
        )
    )
    analysis = result["analysis"]
    _table(
        f"{keyword} / {city} ({analysis['total_jobs']} jobs)",
        {
            **{f"P{p} (K)": analysis[f"salary_p{p}_k"] for p in (25, 50, 75)},
            "Top skills": ", ".join(f"{k} ({n})" for k, n in analysis["top_skills"]),
            **result["suggestions"],
        },
    )


def _job(job_id: str | None, profile: Path | None):
    cfg = load_profile(profile) if profile else None
    if cfg and job_id and cfg.job.id != job_id:
        raise typer.BadParameter("--job-id conflicts with --profile")
    if not cfg and not job_id:
        raise typer.BadParameter("Provide --profile or --job-id")
    return (cfg.job.id if cfg else job_id), cfg


@app.command()
def status(
    job_id: str | None = None, profile: OptionalProfile = None, settings: Settings = DEFAULT
):
    """Show candidate counts and remaining daily quotas."""
    job, cfg = _job(job_id, profile)
    data = pipeline_status(load_settings(settings), job, cfg)
    _table(
        job,
        {
            "Account": data.get("account_id", "default"),
            "Quota scope": data.get("quota_scope", "account"),
            "Total": data["total_candidates"],
            **data["by_state"],
            "Used today (job)": data["actions_today"],
            "Remaining today": data["remaining_today"],
            "Search remaining (1h / day)": (
                f"{data.get('search_remaining_hour', '-')} / "
                f"{data.get('search_remaining_today', '-')}"
            ),
            "Risk lock": data.get("risk_lock") or "None",
        },
    )


@app.command()
def unlock_risk(
    settings: Settings = DEFAULT,
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Confirm clearing the account risk cooldown lock after resolving verification.",
    ),
):
    """Inspect or explicitly clear a persistent account risk cooldown lock."""
    res = clear_risk_lock(load_settings(settings), confirm=yes)
    _table("Risk lock", res)


@app.command()
def report(profile: Profile, settings: Settings = DEFAULT, output_dir: Path | None = None):
    """Export Markdown and CSV from the database."""
    for path in export_existing_reports(
        load_profile(profile), load_settings(settings), output_dir
    ).values():
        typer.echo(path)


def _review(expect_ids, job_id, profile, settings, decision):
    job, _ = _job(job_id, profile)
    with open_repository(load_settings(settings)) as repo:
        _table(decision, update_review_decisions(repo, job, expect_ids, decision))


@app.command()
def approve(
    expect_ids: list[str],
    job_id: str | None = None,
    profile: OptionalProfile = None,
    settings: Settings = DEFAULT,
):
    """Approve the listed candidates for outreach."""
    _review(expect_ids, job_id, profile, settings, "approve")


@app.command()
def reject(
    expect_ids: list[str],
    job_id: str | None = None,
    profile: OptionalProfile = None,
    settings: Settings = DEFAULT,
):
    """Reject the listed candidates."""
    _review(expect_ids, job_id, profile, settings, "reject")


@app.command()
def greet(
    profile: Profile,
    settings: Settings = DEFAULT,
    ids: Annotated[list[str] | None, typer.Option("--ids")] = None,
    message: str = "",
    execute: bool = typer.Option(
        False, "--execute", help="Send approved greetings. Default is preview only."
    ),
):
    """Preview greetings for approved candidates."""
    selected = [v.strip() for item in ids for v in item.split(",") if v.strip()] if ids else None
    entries = asyncio.run(
        greet_approved_candidates(
            load_profile(profile),
            load_settings(settings),
            expect_ids=selected,
            dry_run=not execute,
            custom_message=message,
        )
    )
    typer.echo("Execute" if execute else "Dry-run")
    for entry in entries:
        typer.echo(json.dumps(entry, ensure_ascii=False))


@app.command()
def purge(
    older_than: Annotated[int | None, typer.Option(min=0)] = None, settings: Settings = DEFAULT
):
    """Remove expired raw captures and screenshots."""
    cfg = load_settings(settings)
    days = cfg.privacy.retention_days if older_than is None else older_than
    with open_repository(cfg) as repo:
        _table(
            "Purged",
            repo.purge_old_artifacts(
                Path(cfg.storage.raw_dir), Path(cfg.storage.screenshots_dir), days
            ),
        )
