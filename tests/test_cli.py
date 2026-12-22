"""Exercise commands via Typer with isolated storage."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

from typer.testing import CliRunner

from autoboss import pipeline
from autoboss.cli import app
from autoboss.config import load_profile


def invoke(*args):
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def test_help():
    output = invoke("--help")
    for cmd in (
        "setup-chrome",
        "check",
        "run",
        "demo-run",
        "market-scan",
        "status",
        "report",
        "approve",
        "reject",
        "greet",
        "purge",
    ):
        assert cmd in output


def test_commands(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOBOSS_DB_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    config_dir = Path(__file__).resolve().parents[1] / "config"
    profile = str(config_dir / "profile.example.yaml")
    job_id = load_profile(profile).job.id
    storage = {
        "db_path": "out/autoboss.db",
        "reports_dir": "out/reports",
        "screenshots_dir": "out/screenshots",
        "raw_dir": "out/raw",
    }
    cfg = tmp_path / "settings.yaml"
    cfg.write_text(json.dumps({"storage": storage}), encoding="utf-8")
    opts = ["--settings", str(cfg)]
    prof = [*opts, "--profile", profile]
    job = [*opts, "--job-id", job_id]
    invoke("demo-run", *prof)
    assert Path("data/demo/autoboss.db").exists()
    assert list(Path("data/demo/screenshots").rglob("*.png"))
    assert list(Path("data/demo/reports").glob("*.md"))
    assert not Path(storage["db_path"]).exists()
    output = invoke("demo-run", *prof, "--output-dir", "out")
    assert "COMPLETED" in output and "l3_reviewed" in output
    assert (tmp_path / "out/autoboss.db").exists()
    assert list((tmp_path / "out/screenshots").rglob("*.png"))
    assert "L3_REVIEWED" in invoke("status", *job)
    assert "updated" in invoke("approve", "sample_cand_01", "sample_cand_02", *job)
    invoke("reject", "sample_cand_02", *prof)
    assert "sample_cand_01" in invoke("greet", *prof)
    preview = invoke(
        "greet",
        *prof,
        "--ids",
        "sample_cand_01,sample_cand_02",
        "--ids",
        "sample_cand_03",
        "--message",
        "Test",
    )
    assert "Dry-run" in preview and "sample_cand_01" in preview and "sample_cand_02" not in preview
    assert "APPROVED" in invoke("status", *prof)
    invoke("report", *prof, "--output-dir", "export")
    assert {p.suffix for p in (tmp_path / "export").iterdir()} == {".md", ".csv"}
    market = invoke("market-scan", *prof, "--keyword", "Python", "--city", "上海", "--demo")
    assert all(k in market for k in ("P25", "P50", "P75", "Top skills", "new_keywords"))
    assert "duplicates_skipped" in invoke(
        "run",
        *prof,
        "--mode",
        "demo",
        "--mock-llm",
        "--no-reports",
        "--no-notify",
        "--resume",
        "--skip-l3",
    )
    assert len(list((tmp_path / "out/reports").iterdir())) == 2
    expired = tmp_path / "out/raw/old.json"
    expired.parent.mkdir()
    expired.touch()
    os.utime(expired, (1000000000, 1000000000))
    invoke("purge", *opts)
    assert not expired.exists()
    monkeypatch.setattr(
        pipeline,
        "check_cdp_endpoint",
        AsyncMock(
            return_value={
                "tabs": [{"type": "page", "url": "https://www.zhipin.com/web/boss/recommend"}]
            }
        ),
    )
    info = json.loads(invoke("check", *prof, "--json-output"))
    assert info["login_tab"] and info["remaining_today"]["GREET"] == 20
