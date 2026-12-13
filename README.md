# Autonomous Code Review Agent

An event-driven, production-grade AI Pull Request review service specialized for **Python, FastAPI, and AI/ML codebases**. Built with **FastAPI**, **Model Context Protocol (MCP v2)**, **Google Gemini (gemini-3.5-flash-lite)**, and **Pydantic** structured outputs.

- **Live Web UI:** https://autonomous-code-review-agent-one.vercel.app
- **Swagger / OpenAPI Docs:** https://autonomous-code-review-agent-one.vercel.app/docs

![Autonomous Code Review Agent Live UI](docs/preview.png)

## Architecture & Request Flow

1. **Web Frontend & API Layer (app/main.py, app/static/index.html, app/api/):**
   - `GET /` serves the interactive web frontend for analyzing any public GitHub PR URL, displaying diff stats, syntax-formatted diff snippets per finding, Markdown export, and a **Recent Reviews** history feed.
   - `POST /api/v1/webhooks/github` verifies GitHub `X-Hub-Signature-256` HMAC-SHA256 signatures in constant time, deduplicates retried deliveries via `X-GitHub-Delivery`, validates payloads, and queues reviews asynchronously via FastAPI `BackgroundTasks`.
   - `POST /api/v1/reviews/analyze` provides an on-demand REST endpoint with sliding-window IP rate limiting (`429` + `Retry-After`) returning validated findings, diff stats, and execution latency.
   - `GET /api/v1/reviews/history` returns recent PR review runs (in-memory by default, with optional Upstash Redis REST persistence).
   - `POST /api/v1/reviews/feedback` and `GET /api/v1/reviews/metrics` track finding Accept/Dismiss decisions to publish per-severity dismissal rates (including `medium`/`low` calibration) and rule-clustered dismissal flags (`needs_context_flag`) so noisy rules get richer context instead of lower severity.
2. **GitHub MCP Tool Server (app/mcp_server/github_mcp.py):**
   - Built using the official MCP v2 SDK (`MCPServer`), decoupling GitHub API integration (`get_pr_diff`, `get_file_content`, `post_pr_comment`, `post_pr_review`) from the reasoning agent.
3. **Async State-Machine Workflow (app/agent/):**
   - **Node 1 (`fetch_diff_node`):** Fetches unified PR diffs via MCP and short-circuits cleanly on invalid PRs or rate limits.
   - **Node 2 (`analyze_code_node`):** Pre-filters pure file renames, lockfiles, and generated code (`prepare_diff_for_review`), short-circuiting noise PRs in 0 ms. For reviewable diffs, evaluates up to 25,000 budgeted characters with `gemini-3.5-flash-lite` (suppressing dummy test-fixture secrets), enforces `CodeReviewReport` Pydantic validation with exponential backoff retries on transient errors, and attaches grounded diff snippets (`app/agent/diff_utils.py`).
4. **Severity-Driven Pipeline Gating & PR Write-Back:**
   - `compute_pipeline_action` maps findings deterministically to `block` (`critical`/`high`), `warn` (`medium`/`low`), or `pass` (`0` findings). Set `WEBHOOK_QUIET_ON_PASS=true` to stay silent on clean PRs instead of commenting.
   - After a webhook-triggered review succeeds inside `_run_background_review`, `format_review_comment` renders the summary and `build_inline_comments` maps line-level findings onto the PR diff. `post_pr_review` posts line-by-line review comments via `POST /repos/{owner}/{repo}/pulls/{pr_number}/reviews`, automatically falling back to `post_pr_comment` if no inline lines match or GitHub returns `422`. If `GITHUB_TOKEN` is unset or placeholder, write-back cleanly skips.

## Evaluation Benchmarks

Evaluated against a **10-case golden + adversarial PR dataset** (`evals/dataset.json`) covering SQL injection, ML data leakage, blocking async I/O, hardcoded secrets, clean baseline PRs, plus adversarial edge cases (pure renamed files, generated protobuf code, dummy secrets inside `tests/fixtures/`, and a >25 KB noisy lockfile diff hiding a real SQL injection bug):

| Metric | Result |
| :--- | :--- |
| **Precision** | **100.00%** (5 TP, 0 FP) |
| **Recall** | **100.00%** (5 TP, 0 FN) |
| **F1 Score** | **100.00%** |
| **False Positive Rate** | **0.00%** (5 TN, 0 FP) |
| **Category Classification Accuracy** | **5 / 5** (`security`, `ml_data_leakage`, `performance`) |
| **Adversarial Short-Circuit (Renames & Generated)** | **0 ms** (zero LLM calls, 0 FP) |
| **Pipeline Gate Routing** | **BLOCK** on critical/high, **WARN** on medium/low, **PASS** on clean |

## Local Setup & Running

1. Create and activate a virtual environment:
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
2. Install dependencies:
   python -m pip install -r requirements.txt
3. Configure environment variables:
   Copy-Item .env.example .env
   # Add GEMINI_API_KEY, GITHUB_TOKEN, and GITHUB_WEBHOOK_SECRET in .env
4. Run the API server, evaluation suite, and unit tests:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8001
   .\.venv\Scripts\python.exe -m evals.run_evals
   .\.venv\Scripts\python.exe -m pytest -v
   ```

## Local Webhook Testing

With the server running on port `8001` and `GITHUB_WEBHOOK_SECRET` set in `.env`, send a signed `pull_request` event locally from PowerShell:

```powershell
.\.venv\Scripts\python.exe -c "import hashlib, hmac, httpx, json; secret='your_local_webhook_secret'; body=json.dumps({'action':'opened','repository':{'name':'fastapi','owner':{'login':'fastapi'}},'pull_request':{'number':1}}).encode(); sig='sha256='+hmac.new(secret.encode(),body,hashlib.sha256).hexdigest(); r=httpx.post('http://127.0.0.1:8001/api/v1/webhooks/github', content=body, headers={'X-GitHub-Event':'pull_request','X-Hub-Signature-256':sig,'Content-Type':'application/json'}); print(r.status_code, r.json())"
```

## Continuous Integration

GitHub Actions (`.github/workflows/ci.yml`) runs `python -m pytest -v` on `ubuntu-latest` with Python 3.11 for every push and pull request targeting `main`.
