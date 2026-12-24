---
name: autoboss
description: Local-first AI candidate sourcing and resume screening workflow for BOSS Zhipin (native CDP passive interception, L1/L2/L3 AI funnel, SQLite dedup, Markdown/CSV reports, and human-in-the-loop MCP greeting).
---

# AutoBoss Agent Skill

Use this skill when screening candidates on BOSS Zhipin or local resume folders with AutoBoss.

## Safety & Compliance Rules
1. **Never bypass CAPTCHAs, sliders, or verification gates.** If AutoBoss reports `CIRCUIT_BROKEN`, a persistent 24-hour SQLite risk lock is written for that `account_id`. Stop immediately, let the account rest and resolve verification manually in Chrome, and only clear the lock explicitly via `autoboss unlock-risk --yes` or `autoboss_clear_risk_lock(confirm=True)`.
2. **Never bypass `RateLimiter` or fire raw `fetch('/wapi/...')` search bursts.** Always use passive browser navigation/scroll interception through AutoBoss collectors so frontend telemetry, hourly/daily account-wide `SEARCH` caps (`<=12/h`, `<=35/day`), `25-55s` keyword cooldowns, `2-4 min` batch rests, and `<=2` cities/run limits are enforced.
3. **Isolate browser profiles per BOSS account.** Configure distinct `cdp.account_id` (or `AUTOBOSS_CDP_ACCOUNT_ID`) so each recruiter account uses its own Chrome `user_data_dir`, and never run bulk searches across two accounts on the same IP back-to-back.
4. **Never greet unapproved candidates.** Always export the screening report, let the human review and approve specific `expect_id`s, preview greetings with `dry_run=True` first, and only execute greetings upon explicit user approval.
5. **Keep candidate PII local.** Leave `privacy.mask_pii_before_llm: true` enabled when calling external LLM APIs and run `autoboss purge` periodically.

## Standard Workflow

1. **Launch Isolated Chrome & Preflight Check**
   ```powershell
   autoboss setup-chrome
   # User logs in manually in the isolated Chrome window
   autoboss check --profile config/profile.yaml
   ```

2. **Optional Market Calibration**
   ```powershell
   autoboss market-scan --keyword "AI Agent" --city "上海" --profile config/profile.yaml
   ```
   (Run after `setup-chrome` for live capture, or pass `--demo` to test offline without Chrome.)

3. **Run Screening Pipeline**
   - Offline demo verification:
     ```powershell
     autoboss demo-run
     ```
   - Local PDF/DOCX/TXT/MD resume folder:
     ```powershell
     autoboss run --profile config/profile.yaml --mode local --local-dir ./resumes
     ```
   - Live BOSS Zhipin recruiter passive CDP capture:
     ```powershell
     autoboss run --profile config/profile.yaml --mode boss
     ```

4. **Review, Approve & Safe Greet**
   ```powershell
   autoboss status --profile config/profile.yaml
   autoboss approve "cand_01" "cand_02" --profile config/profile.yaml
   autoboss greet --profile config/profile.yaml              # Dry-run preview (default)
   autoboss greet --profile config/profile.yaml --execute    # Execute rate-limited greeting
   ```

## MCP Tools (`autoboss-mcp`) — Recommended Agent-First Flow
When connected via FastMCP (`autoboss-mcp`), the user commands the Agent in natural language:
1. `autoboss_launch_browser` -> launch isolated Chrome for user login
2. `autoboss_check_environment` -> verify recruiter login state & remaining quotas
3. `autoboss_configure_job` -> create/update `config/profile.yaml` directly from user JD
4. `autoboss_market_calibration` -> optional salary & skill calibration
5. `autoboss_collect_candidates` -> collect via passive CDP + L1 rule filtering (no external LLM key needed)
6. `autoboss_fetch_candidate_detail` -> fetch detail JSON / Canvas PNG for shortlisted candidates
7. `autoboss_save_evaluation` -> save the Agent's own L2/L3 score, tier, highlights, risks & greeting draft
8. `autoboss_run_screening` -> optional batch automated L1->L2->L3 run with configured LLM API
9. `autoboss_pipeline_status` / `autoboss_list_candidates` / `autoboss_get_candidate_detail`
10. `autoboss_review_decision` -> record human `approve` / `reject` / `skip`
11. `autoboss_export_report` -> generate Markdown decision dashboard & CSV
12. `autoboss_greet_approved` -> preview (`dry_run=True` default) or send rate-limited greetings to `APPROVED` candidates
13. `autoboss_list_inbound_candidates` / `autoboss_inspect_inbound_candidate` -> read proactively-messaged candidates in the BOSS chat inbox (新招呼/未读), inspect online resume & Canvas screenshot (read-only), and save to SQLite for AI scoring
14. `autoboss_clear_risk_lock` -> inspect or explicitly clear an account's persistent risk cooldown lock (`confirm=True` required) after manual recovery
