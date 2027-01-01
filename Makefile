.PHONY: help install dev test timescaledb-test lint format clean compose-up compose-down host-update smoke-check backup frontend-smoke frontend-smoke-ci backend-smoke-ci cloud-smoke infra-check dagster mlflow api frontend frontend-test frontend-build frontend-bundle-check published-compat-check branch-flow-check tracker-links-check compare-reports rc-start rc-stop rc-status rc-attach

FRONTEND_SMOKE_IMAGE ?= shiro-frontend-smoke
FRONTEND_SMOKE_PORT ?= 8080
RC_SESSION ?= claude-rc-$(notdir $(CURDIR))
RC_ARGS ?=
RC_STOP_TIMEOUT ?= 10
# 同一台機器上的所有 worktree 共用這把鎖，第二個 make test 會等第一個跑完。
TEST_LOCK ?= $(or $(TMPDIR),/tmp)/shiro-mlops-make-test.lock
TEST_WORKERS ?= auto

# 正式環境只由主要 checkout（data/ 所在處）啟停與更新；開發在 git worktree 的連結工作樹（ADR-0020 §2.8）。
# 連結工作樹的 git dir 不等於共用的 git dir。compose 的 container_name 固定，在連結工作樹執行會換掉正式環境的容器。
REFUSE_IN_LINKED_WORKTREE = @if [ "$$(git rev-parse --path-format=absolute --git-dir)" != "$$(git rev-parse --path-format=absolute --git-common-dir)" ]; then \
		echo "Refused: $(CURDIR) is a linked git worktree; run make $@ in the main checkout." >&2; exit 1; \
	fi

help:
	@echo "Available commands:"
	@echo "  make install       Install dependencies using uv"
	@echo "  make dev           Run FastAPI locally in development mode"
	@echo "  make frontend      Run the Forecast View and Engineering Console Vite dev servers"
	@echo "  make frontend-test Run frontend Vitest suites and workspace tooling tests"
	@echo "  make frontend-build Type-check and build both frontend apps"
	@echo "  make frontend-bundle-check Verify the built Forecast View carries no Engineering Console trace or on-demand predict call (after frontend-build)"
	@echo "  make published-compat-check BASE=<ref> Check the Forecast View still reads the published JSON fixtures of <ref> (CI: the PR base on PRs into main)"
	@echo "  make branch-flow-check BASE=<sha> HEAD=<sha> HEAD_REF=<owner:branch> Judge a PR into main by the stop-loss rule at BASE, as CI's Branch Flow does (defaults: origin/main, HEAD, the current branch)"
	@echo "  make tracker-links-check List what is out of step on the issue tracker (links that no longer render or resolve, blockers, milestone descriptions), as the weekly Tracker Links workflow does"
	@echo "  make compare-reports BASE=<commit> Run the gate scenarios with the code and task configs of <commit> and of the working tree, and list every report value that differs (ARGS=\"--every-hour | --only <scenario>\")"
	@echo "  make dagster       Run Dagster webserver locally"
	@echo "  make mlflow        Run MLflow UI locally"
	@echo "  make test          Run the whole Python test suite in parallel, one pytest worker per physical core (TEST_WORKERS=logical for every logical core); the summary lists failures, errors and skip reasons"
	@echo "  make timescaledb-test Run the TimescaleDB tests make test skips, in a throwaway container (needs Docker; ARGS=\"-k <expression>\")"
	@echo "  make lint          Check code style and lint with ruff"
	@echo "  make format        Format code with ruff"
	@echo "  make compose-up    Rebuild images from current source and start full local stack"
	@echo "  make compose-down  Stop full local stack"
	@echo "  make host-update   Move the deployment checkout to origin/main and record it (ARGS=\"--to <sha> | --force\")"
	@echo "  make smoke-check   Verify the host checkout and image dependencies, then schedules, per-task readiness, forecast issuing, the load source constraint and the last backup in the Dagster container"
	@echo "  make backup        Back up the on-prem data to S3 now, as the daily backup does (e.g. before a schema or MLflow migration)"
	@echo "  make frontend-smoke Verify both built apps (/, /history, /console/) and same-origin API routing through Nginx"
	@echo "  make frontend-smoke-ci Build the frontend image and run the CI Nginx smoke (FRONTEND_SMOKE_PORT=$(FRONTEND_SMOKE_PORT))"
	@echo "  make backend-smoke-ci Build the backend images, start the API and MLflow, and run the CI backend smoke"
	@echo "  make cloud-smoke   Verify the deployed Forecast View URL (ARGS=\"--base-url <forecast_view_url>\")"
	@echo "  make infra-check   Test CloudFront Functions and the interim Cloudflare Worker, then check formatting and validity and run Terraform tests offline for all three Terraform layers, then check the two Lambda zips' entries"
	@echo "  make rc-start      Start Claude Remote Control in a detached tmux session (no-op if running; RC_ARGS=\"...\")"
	@echo "  make rc-stop       Stop Claude Remote Control: Ctrl-C first, kill after RC_STOP_TIMEOUT=$(RC_STOP_TIMEOUT)s (no-op if stopped)"
	@echo "  make rc-status     Show whether the Remote Control tmux session ($(RC_SESSION)) is running"
	@echo "  make rc-attach     Attach to the Remote Control tmux session"
	@echo "  make clean         Clean temporary files and caches"

install:
	uv sync --all-packages --all-extras

dev:
	uv run uvicorn shiro_mlops.service.api:app --reload --host 0.0.0.0 --port 8000

# 先 cd 再執行 pnpm，不用 --dir：corepack 只從目前目錄往上找 package.json 的 packageManager，
# 在根目錄找不到就改用自己的預設版本，pnpm 會因版本不符而停止。
frontend:
	cd frontend && pnpm run dev

frontend-test:
	cd frontend && pnpm run test

frontend-build:
	cd frontend && pnpm run build

frontend-bundle-check:
	node scripts/check_forecast_view_bundle.mjs

published-compat-check:
	scripts/check_published_compat.sh "$(BASE)"

branch-flow-check:
	scripts/ci_branch_flow.sh main "$(or $(HEAD_REF),local:$(shell git branch --show-current))" "$(or $(BASE),origin/main)" "$(or $(HEAD),HEAD)"

tracker-links-check:
	uv run --no-project python scripts/tracker_links.py scan

compare-reports:
	uv run python scripts/compare_gate_reports.py --base "$(or $(BASE),$(error BASE is required: make compare-reports BASE=<commit>))" $(ARGS)

dagster:
	DAGSTER_HOME=.dagster_home uv run dagster dev -f src/shiro_mlops/pipelines/definitions.py

mlflow:
	uv run mlflow server --backend-store-uri sqlite:///mlflow.db --default-artifact-root ./mlruns --port 5001

# worker 數預設 auto，依實體核心數，不佔滿邏輯核心：開發用的 worktree 可能與正式環境在同一台主機。
# CI 的機器不與別人共用，以 TEST_WORKERS=logical 用滿邏輯核心。
# 每個 worker 的數學函式庫只開一條執行緒，由 tests/conftest.py 設定。
# -q 也會縮短斷言失敗的差異，verbosity_assertions=1 保留與 -v 相同的內容；寫進 pyproject.toml 會讓 -vv 失效。
test:
	uv run --no-project python scripts/run_exclusive.py "$(TEST_LOCK)" -- \
		uv run pytest tests/ -q -o verbosity_assertions=1 -n "$(TEST_WORKERS)" --dist worksteal

timescaledb-test:
	scripts/run_timescaledb_tests.sh $(ARGS)

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

# 前端映像內含原始碼；API 與 Dagster 映像只含正式相依，執行掛載的工作樹。不帶 --build 時 Compose
# 沿用既有映像：前端的修正不會生效，相依變動後 API 與 Dagster 也會因相依不一致而拒絕啟動。
# 先以主機使用者建立 docker/docker-compose.yml 的 bind mount 來源 data/ 與 data/published/；
# 來源不存在時，Docker 會在主機上以 root 建立。
compose-up:
	$(REFUSE_IN_LINKED_WORKTREE)
	mkdir -p data/published
	docker compose --env-file .env -f docker/docker-compose.yml up -d --build

compose-down:
	$(REFUSE_IN_LINKED_WORKTREE)
	docker compose -f docker/docker-compose.yml down

# 只改 serving/ 時直接 fast-forward；其他變更等 run 結束、停 API 與 Dagster、更新、重建並執行 smoke check。
host-update:
	$(REFUSE_IN_LINKED_WORKTREE)
	uv run python -m shiro_mlops.deployment.host_update $(ARGS)

# ARGS=--require-ready 會在冷啟動累積未完成時也回傳非零。
# 主機端檢查（主要 checkout 的分支、未提交的變更、更新紀錄）在主機上執行，容器內沒有 git；任一邊失敗即回傳非零。
smoke-check:
	@status=0; \
	uv run python -m shiro_mlops.deployment.host_check || status=1; \
	docker compose -f docker/docker-compose.yml exec dagster-webserver \
		python -m shiro_mlops.pipelines.smoke_check $(ARGS) || status=1; \
	exit $$status

# 執行每日備份的同一個 job，結果留在 Dagster 的執行紀錄；run 失敗時回傳非零。
backup:
	docker compose -f docker/docker-compose.yml exec dagster-webserver \
		dagster job execute -f /workspace/src/shiro_mlops/pipelines/definitions.py -j on_prem_backup_job

frontend-smoke:
	uv run --no-project python scripts/smoke_nginx.py $(ARGS)

frontend-smoke-ci:
	docker build -t $(FRONTEND_SMOKE_IMAGE) frontend
	scripts/ci_nginx_smoke.sh $(FRONTEND_SMOKE_IMAGE) $(FRONTEND_SMOKE_PORT)

backend-smoke-ci:
	scripts/ci_backend_smoke.sh

cloud-smoke:
	uv run --no-project python scripts/smoke_cloudfront.py $(ARGS)

infra-check:
	scripts/infra_check.sh

# `=` 前綴讓 tmux 精確比對名稱，避免 claude-rc-x 誤配到 claude-rc-xy。
# claude 直接當 session 的主程序：claude 結束 session 即消失，session 存在與否就代表是否在跑。
# env -u CLAUDECODE：從 Claude Code 內呼叫 make 時，避免子程序被判定為巢狀 session。
rc-start:
	@if tmux has-session -t '=$(RC_SESSION)' 2>/dev/null; then \
		echo "Remote Control already running in tmux session '$(RC_SESSION)'"; \
	else \
		tmux new-session -d -s '$(RC_SESSION)' -c '$(CURDIR)' "env -u CLAUDECODE claude remote-control $(RC_ARGS)" && \
		echo "Started Remote Control in tmux session '$(RC_SESSION)' (make rc-attach to view)"; \
	fi

# 先送 Ctrl-C 讓 Remote Control 正常結束並向 claude.ai 註銷，逾時才強制 kill-session。
rc-stop:
	@if ! tmux has-session -t '=$(RC_SESSION)' 2>/dev/null; then \
		echo "Remote Control not running (no tmux session '$(RC_SESSION)')"; \
		exit 0; \
	fi; \
	tmux send-keys -t '=$(RC_SESSION):' C-c; \
	for _ in $$(seq $(RC_STOP_TIMEOUT)); do \
		tmux has-session -t '=$(RC_SESSION)' 2>/dev/null || { echo "Stopped Remote Control"; exit 0; }; \
		sleep 1; \
	done; \
	tmux kill-session -t '=$(RC_SESSION)' 2>/dev/null || true; \
	echo "Remote Control did not exit within $(RC_STOP_TIMEOUT)s; killed tmux session '$(RC_SESSION)'"

rc-status:
	@if tmux has-session -t '=$(RC_SESSION)' 2>/dev/null; then \
		echo "running: tmux session '$(RC_SESSION)'"; \
	else \
		echo "stopped"; \
	fi

rc-attach:
	tmux attach-session -t '=$(RC_SESSION)'

clean:
	rm -rf .pytest_cache .ruff_cache .coverage htmlcov dist build .dagster_home mlruns
	find . -type d -name "__pycache__" -exec rm -rf {} +
