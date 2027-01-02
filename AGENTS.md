# AGENTS.md

> - Created: 2026-08-23
> - Last Updated: 2027-01-02

Welcome to `shiro-mlops`. This repository is a hybrid Local/AWS MLOps platform for dynamic horizon power load forecasting.

## Essential Context Pointers

- **Domain Glossary & Semantics**: Read [GLOSSARY.md](GLOSSARY.md) for business context, power grid terminology, and degraded forecast definitions.
- **System & Data Specifications**: `docs/reference/` holds the current contracts, one file per area; edit them in the same PR as the code they describe.
  - [data-contracts.md](docs/reference/data-contracts.md): source schemas, TimescaleDB hypertables, time-correctness rules for training features, artifact serialization, the raw-response source list, object keys and metadata, their historical backfill (audit and upload), their import (ledger, states, mirror and command), the comparison of two databases' ingestion tables, the backup's object keys.
  - [rest-api.md](docs/reference/rest-api.md): REST contracts.
  - [dagster-schedules.md](docs/reference/dagster-schedules.md): Dagster assets, jobs, schedules, minimum accumulation, the host's success signals.
  - [data-explorer.md](docs/reference/data-explorer.md): Data Explorer boundaries and query behaviour.
  - [ml-tasks.md](docs/reference/ml-tasks.md): task config schema, contracts, task types, ml_tasks, runner, model store.
  - [frontend-locale.md](docs/reference/frontend-locale.md): frontend locale and formatting.
  - [lab.md](docs/reference/lab.md): `lab/` data freeze, backtest, hand-off and report contracts.
  - [forecast-view-hosting.md](docs/reference/forecast-view-hosting.md): S3 + CloudFront hosting of the Forecast View.
  - [cloud-fetch.md](docs/reference/cloud-fetch.md): the data layer's cloud fetch: write-once raw-responses bucket, fetch Lambda and its zip, schedules and retries, CWA key parameter, roles, and the notifications (success metric, alarms, SNS topic, Discord forwarder).
  - [terraform-state-and-deployment.md](docs/reference/terraform-state-and-deployment.md): the three Terraform layers (bootstrap, main configuration, data), S3 remote state and locking, the data layer's name contract, the backup bucket, the alarms for a stalled on-prem import or backup, and the GitHub OIDC roles' trust, permissions and explicit denies.
  - [github-rulesets.md](docs/reference/github-rulesets.md): GitHub Rulesets for branches and release tags, required status checks, bypass actors; the exported JSON lives in `.github/rulesets/`.
  - [github-repository-settings.md](docs/reference/github-repository-settings.md): GitHub settings outside the rulesets: visibility, fork PR approval for Actions, security features, maintainer email privacy.
  - [markdown-metadata.md](docs/reference/markdown-metadata.md): the Markdown header contract every doc follows: H1 on line 1, the `> - Key: value` metadata block, allowed keys, `Status` values and the `doc-metadata` rule codes. Read it before creating a doc or editing a header.
- **Architecture Decisions**: [docs/adr/](docs/adr/) records why each hard-to-reverse choice was made; the file names state the decisions. Before changing:
  - an existing table: [ADR-0017](docs/adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md). The change is a migration, not a DDL edit.
  - task config, task types, model persistence or how a model goes live: [ADR-0018](docs/adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md), [ADR-0019](docs/adr/0019-serve-models-by-declaration-with-platform-owned-inference.md) and [ADR-0020](docs/adr/0020-hand-off-trained-models-and-pin-the-serving-model.md); the contracts are in ml-tasks.md and data-contracts.md.
  - where features are computed or stored: [ADR-0023](docs/adr/0023-compute-features-on-read-without-a-feature-store.md). There is no feature store; training, serving and research compute features on read with the same code.
  - what `lab/` and `src/` share: [ADR-0011](docs/adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md).
  - anything served from the cloud: [ADR-0015](docs/adr/0015-publish-forecast-view-as-static-precomputed-output.md). The static, precomputed Forecast View is the only public cloud surface.
  - how external data is fetched, stored or imported, and what is backed up to S3: [ADR-0021](docs/adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md). Fetching moves to the cloud and S3 holds the raw responses; until the M12 cutover the host still fetches, as `docs/reference/` describes.
  - what issues forecasts, the forecast track record, which ML task the Forecast View shows, or the API's task endpoints: [ADR-0022](docs/adr/0022-keep-issued-forecasts-per-ml-task-and-remove-single-task-api-aliases.md). Issued forecasts and the track record are per ML task, opted into by task config; on-demand predict, readiness and model status are only at each ML task's own entry, as `docs/reference/` describes.
  - workflows: [ADR-0016](docs/adr/0016-make-repository-public.md). The repository is public: Actions logs are public, fork PRs must be assumed, and self-hosted runners and push rulesets are out.
- **Research Workspace (`lab/`)**: `lab/` is a `uv` workspace member that depends unidirectionally on `shiro_mlops` (`src/` must NEVER import `lab`). Use it to read data freezes (`open_freeze`, ADR-0018), run rolling-origin backtests (滾動起點回測), and record hyperparameter studies under `lab/<YYYY-MM-DD>-<topic>/`.
- **Rules of ML**: [docs/explanation/rules-of-ml.md](docs/explanation/rules-of-ml.md) maps Google's 43 rules onto this repo, with the known gaps. Read it before changing features, training objectives, evaluation or adoption criteria, monitoring, or the training/serving data path.
- **Milestones & Work Tickets**: planning lives in GitHub. Milestones group each unfinished `M<n>`'s issues; goals, acceptance criteria, Definition of Done and status live in the issues, and operational acceptance has its own `ops-acceptance` issues. Before planning work, or opening or revising an issue, see [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).
- **Code Review Standards**: When reviewing a change, apply [CODING_STANDARDS.md](CODING_STANDARDS.md) for repo-specific judgement rules; mechanical rules run in CI.
- **Operational Guides**:
  - Tutorial: [docs/tutorials/quickstart-local-prediction.md](docs/tutorials/quickstart-local-prediction.md)
  - Full Local Stack: [docs/how-to/run-full-local-stack.md](docs/how-to/run-full-local-stack.md)
  - Lab Research Study: [docs/how-to/run-lab-study.md](docs/how-to/run-lab-study.md)
  - AWS Deployment: [docs/how-to/deploy-aws-infrastructure.md](docs/how-to/deploy-aws-infrastructure.md)
  - Backup Restore: [docs/how-to/restore-on-prem-backup.md](docs/how-to/restore-on-prem-backup.md)
  - Notifications: [docs/how-to/handle-notifications.md](docs/how-to/handle-notifications.md)
  - Host Update: [docs/how-to/update-host-deployment.md](docs/how-to/update-host-deployment.md)

## Development Loop & Commands

Always use `uv` for Python virtual environment and dependency management:

```bash
# Sync dependencies
uv sync --all-packages --all-extras

# While working, run the affected test files; the whole suite takes minutes
uv run pytest tests/unit/test_task_definition.py -v

# Run the whole offline test suite in parallel, as CI does: once before opening a PR or updating an open one;
# a second run on the same machine waits for the first
make test

# When you change a migration, SQL, a store or the import, also run the TimescaleDB tests `make test` skips.
# They need Docker: in a cloud session it is installed but not started, and this target then prints the
# command that starts it
make timescaledb-test

# Before claiming a gate change keeps behaviour, compare its reports with a base commit's and paste the
# output into the PR
make compare-reports BASE=<commit>

# Test the lab research workspace
uv run --package lab pytest lab/tests -v

# Freeze the stored data for lab research into the main checkout's data/lab/freezes/ (read it with open_freeze)
uv run python -m shiro_mlops.freeze

# List the standard backtest origins a freeze offers
uv run --package lab python -m lab.origins dynamic_horizon_forecast --freeze <freeze>.sqlite

# Lint & formatting checks
uv run ruff check .
uv run ruff format --check .

# Type check src/, lab/ and scripts/ (settings in pyproject.toml [tool.mypy]).
# Lab studies are checked one at a time.
uv run mypy
for study in lab/*/study.py; do [ -e "$study" ] || continue; uv run mypy "$study"; done

# Repository convention & Markdown checks (also run in CI)
uv run python scripts/check_conventions.py --base origin/dev
npx markdownlint-cli2 "**/*.md"

# Local API dev server
uv run uvicorn shiro_mlops.service.api:app --host 0.0.0.0 --port 8000
```

## Engineering Principles for Agents

1. **Red-Green-Refactor**: Always write or update tests before or alongside code changes.
2. **Offline Unit/Integration Tests**: Tests in `tests/` must NOT depend on external live APIs; use fixtures in `tests/fixtures/`.
3. **No Implementation Details in GLOSSARY.md**: `GLOSSARY.md` is strictly reserved for business domain terms. Technical details belong in `docs/reference/` or `docs/adr/`.
4. **Diátaxis Discipline**: When adding docs, adhere strictly to the 4 quadrants (Tutorial, How-To, Reference, Explanation).
5. **Never Develop in the Main Checkout**: The main checkout holds the host's `data/` and stays on `main`, moved only by `make host-update` (ADR-0020 §2.8). Work in a linked worktree (`git worktree add`), where `make compose-up`, `make compose-down` and `make host-update` refuse to run.

## Agent skills

### Issue tracker, PR base branch & PR body

GitHub issues via `gh` CLI. Feature/fix PRs use base `dev` (`gh pr create --base dev`); `main` receives only `dev` release merges. Write every PR body with the `pr` skill. A cloud session writes issue, comment and milestone text through `scripts/tracker_links.py`. See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

### Triage labels

Canonical five-role triage vocabulary. A cloud session doesn't start an issue labelled `local-only`. See [docs/agents/triage-labels.md](docs/agents/triage-labels.md).

### Tech debt

Tech debt lives as GitHub issues labelled `tech-debt`; code markers take the form `TODO(#123)`. See [docs/agents/tech-debt.md](docs/agents/tech-debt.md).

### Domain docs

Single-context layout (`GLOSSARY.md` + `docs/adr/`). See [docs/agents/domain.md](docs/agents/domain.md).
