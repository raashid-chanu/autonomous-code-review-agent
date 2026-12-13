import asyncio
import os
from dotenv import load_dotenv
from google import genai
from google.genai import types
from app.agent.diff_utils import enrich_report_with_diff, prepare_diff_for_review
from app.agent.schemas import CodeReviewReport
from app.agent.state import ReviewState
from app.mcp_server.github_mcp import get_pr_diff

load_dotenv()

SYSTEM_PROMPT = """You are a senior Staff Software & ML Engineer conducting a Pull Request review.
Focus strictly on high-signal issues in Python, FastAPI, and AI/ML codebases:
1. Logic bugs, edge cases, and unhandled exceptions.
2. Security vulnerabilities (SQL injection, hardcoded production secrets, missing auth/validation).
3. ML/Data issues (train/test data leakage, unseeded randomness, silent NaN propagation).
4. Performance bottlenecks (blocking I/O in async FastAPI routes, N+1 queries).

False-positive suppression rules (CRITICAL for precision):
- Do NOT flag dummy/placeholder secrets, mock tokens, or synthetic credentials inside test files or fixtures (e.g., tests/, test_*.py, conftest.py, fixtures/, testdata/, *.example).
- Do NOT flag pure file renames, lockfiles, or generated code.
- Ignore trivial formatting nitpicks unless they cause real bugs.
- If the diff is clean or only contains safe refactoring/tests, return findings: [] and risk_level: "low".

When an issue appears on an added or modified line in the diff, provide its exact 1-based new-file line_number from the @@ hunk header (leave code_snippet null). Be concise and concrete."""


async def fetch_diff_node(state: ReviewState) -> dict:
    """Fetch the PR diff using the GitHub MCP tool."""
    diff = await get_pr_diff(state["owner"], state["repo"], state["pr_number"])
    if diff.startswith("Error:"):
        return {"error": diff}
    return {"raw_diff": diff[:250000], "error": None}


async def analyze_code_node(state: ReviewState) -> dict:
    """Analyze the filtered PR diff with Gemini, retrying on transient 503/429 errors."""
    filtered_diff, parsed_meta = prepare_diff_for_review(state["raw_diff"], max_chars=25000)
    if not filtered_diff.strip():
        parts: list[str] = []
        if parsed_meta.renamed_files:
            parts.append(f"{len(parsed_meta.renamed_files)} pure file rename(s)")
        if parsed_meta.skipped_generated_files:
            parts.append(f"{len(parsed_meta.skipped_generated_files)} generated/lockfile change(s)")
        detail = " and ".join(parts) if parts else "no reviewable source code changes"
        return {
            "review_report": CodeReviewReport(
                summary=f"No actionable code changes to review ({detail}).",
                risk_level="low",
                findings=[],
            ),
            "error": None,
        }

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or api_key == "your_gemini_api_key_here":
        return {"error": "GEMINI_API_KEY is missing in .env."}

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=45000),
    )
    prompt = (
        f"Review this Pull Request diff from {state['owner']}/{state['repo']} "
        f"(PR #{state['pr_number']}):\n\n```diff\n{filtered_diff}\n```"
    )

    max_retries = 3
    last_error = ""

    for attempt in range(max_retries):
        try:
            response = await asyncio.to_thread(
                client.models.generate_content,
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=CodeReviewReport,
                    temperature=0.1,
                ),
            )
            report = CodeReviewReport.model_validate_json(response.text)
            enrich_report_with_diff(report, state["raw_diff"])
            return {"review_report": report, "error": None}
        except Exception as exc:
            last_error = str(exc)
            is_transient = any(
                code in last_error
                for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "timed out", "Timeout")
            )
            if is_transient and attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            break

    return {"error": f"Gemini analysis failed: {last_error}"}
