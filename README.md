# Autonomous Code Review Agent

An event-driven, production-grade AI Pull Request review service specialized for **Python, FastAPI, and AI/ML codebases**. Built with **FastAPI**, **Model Context Protocol (MCP v2)**, **Google Gemini (gemini-3.5-flash-lite)**, and **Pydantic** structured outputs.

## Architecture & Request Flow

1. **Webhook & API Layer (app/api/):**
   - POST /api/v1/webhooks/github verifies GitHub X-Hub-Signature-256 HMAC-SHA256 signatures in constant time and queues reviews asynchronously via FastAPI BackgroundTasks.
   - POST /api/v1/reviews/analyze provides an on-demand REST endpoint returning validated findings and execution latency.
2. **GitHub MCP Tool Server (app/mcp_server/github_mcp.py):**
   - Built using the official MCP v2 SDK (MCPServer), decoupling GitHub API integration (get_pr_diff, get_file_content) from the reasoning agent.
3. **Async State-Machine Workflow (app/agent/):**
   - **Node 1 (fetch_diff_node):** Fetches unified PR diffs via MCP and short-circuits cleanly on invalid PRs or rate limits.
   - **Node 2 (analyze_code_node):** Evaluates diffs for logic bugs, security vulnerabilities, ML train/test data leakage, and async FastAPI bottlenecks—enforcing a strict CodeReviewReport Pydantic schema with exponential backoff retries on transient 503/429 API errors.

## Evaluation Benchmarks

Evaluated against a 6-case golden PR dataset (evals/dataset.json) covering SQL injection, ML data leakage, blocking async I/O, hardcoded secrets, and clean baseline PRs:

| Metric | Result |
| :--- | :--- |
| **Precision** | **100.00%** (4 TP, 0 FP) |
| **Recall** | **100.00%** (4 TP, 0 FN) |
| **F1 Score** | **100.00%** |
| **False Positive Rate** | **0.00%** (2 TN, 0 FP) |
| **Category Classification Accuracy** | **4 / 4** (security, ml_data_leakage, performance) |
| **Average End-to-End Latency** | **6,780 ms** (including automatic retry recovery) |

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
   python -m uvicorn app.main:app --reload --port 8001
   python -m evals.run_evals
   python -m pytest -v
