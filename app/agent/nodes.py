import os
from dotenv import load_dotenv
from google import genai
from google.genai import types
from app.agent.schemas import CodeReviewReport
from app.agent.state import ReviewState
from app.mcp_server.github_mcp import get_pr_diff

load_dotenv()

SYSTEM_PROMPT = """You are a senior Staff Software & ML Engineer conducting a Pull Request review.
Focus strictly on high-signal issues in Python, FastAPI, and AI/ML codebases:
1. Logic bugs, edge cases, and unhandled exceptions.
2. Security vulnerabilities (SQL injection, hardcoded secrets, missing auth/validation).
3. ML/Data issues (train/test data leakage, unseeded randomness, silent NaN propagation).
4. Performance bottlenecks (blocking I/O in async FastAPI routes, N+1 queries).

Ignore trivial formatting nitpicks unless they cause real bugs. Be concise and concrete."""


async def fetch_diff_node(state: ReviewState) -> dict:
    """Fetch the PR diff using the GitHub MCP tool."""
    diff = await get_pr_diff(state["owner"], state["repo"], state["pr_number"])
    if diff.startswith("Error:"):
        return {"error": diff}
    # Cap very large diffs to stay within fast context limits for MVP
    return {"raw_diff": diff[:25000], "error": None}


async def analyze_code_node(state: ReviewState) -> dict:
    """Analyze the PR diff with Gemini and enforce the Pydantic review schema."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or api_key == "your_gemini_api_key_here":
        return {"error": "GEMINI_API_KEY is missing in .env."}

    client = genai.Client(api_key=api_key)
    prompt = (
        f"Review this Pull Request diff from {state['owner']}/{state['repo']} "
        f"(PR #{state['pr_number']}):\n\n```diff\n{state['raw_diff']}\n```"
    )

    try:
        response = client.models.generate_content(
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
        return {"review_report": report, "error": None}
    except Exception as exc:
        return {"error": f"Gemini analysis failed: {exc}"}
