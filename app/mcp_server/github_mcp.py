import base64
import os
import httpx
from dotenv import load_dotenv

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - fallback for MCP v1 environments
    from mcp.server.fastmcp import FastMCP as MCPServer

load_dotenv()

mcp = MCPServer("github-code-review-tools")

GITHUB_API_BASE = "https://api.github.com"


def _get_headers(accept: str = "application/vnd.github.v3+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "autonomous-code-review-agent",
    }
    token = os.getenv("GITHUB_TOKEN")
    if token and token != "your_github_personal_access_token_here":
        headers["Authorization"] = f"Bearer {token}"
    return headers


@mcp.tool()
async def get_pr_diff(owner: str, repo: str, pr_number: int) -> str:
    """Fetch the raw unified diff for a GitHub Pull Request."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
    headers = _get_headers(accept="application/vnd.github.v3.diff")

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(url, headers=headers)
        if response.status_code == 404:
            return f"Error: PR #{pr_number} not found in {owner}/{repo}."
        if response.status_code == 403:
            return "Error: GitHub API rate limit exceeded. Add GITHUB_TOKEN to .env."
        response.raise_for_status()
        return response.text


@mcp.tool()
async def get_file_content(owner: str, repo: str, path: str, ref: str = "main") -> str:
    """Fetch the decoded text content of a file from a GitHub repository."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{path}"
    headers = _get_headers()

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(url, headers=headers, params={"ref": ref})
        if response.status_code == 404:
            return f"Error: File '{path}' not found at ref '{ref}' in {owner}/{repo}."
        if response.status_code == 403:
            return "Error: GitHub API rate limit exceeded. Add GITHUB_TOKEN to .env."
        response.raise_for_status()

        data = response.json()
        if "content" not in data:
            return f"Error: '{path}' is not a readable text file."
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")


@mcp.tool()
async def post_pr_comment(owner: str, repo: str, pr_number: int, body: str) -> str:
    """Post a Markdown review comment on a GitHub Pull Request."""
    token = os.getenv("GITHUB_TOKEN")
    if not token or token == "your_github_personal_access_token_here":
        return "Skipped: GITHUB_TOKEN not configured."

    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{pr_number}/comments"
    headers = _get_headers()

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, headers=headers, json={"body": body})
        if response.status_code == 404:
            return f"Error: PR #{pr_number} not found in {owner}/{repo}."
        if response.status_code in (401, 403):
            return (
                f"Error: GitHub API rejected comment ({response.status_code}). "
                "Check GITHUB_TOKEN permissions."
            )
        response.raise_for_status()
        data = response.json()
        return f"Posted comment to {owner}/{repo}#{pr_number}: {data.get('html_url', 'ok')}"


@mcp.tool()
async def post_pr_review(
    owner: str,
    repo: str,
    pr_number: int,
    summary_body: str,
    inline_comments: list[dict] | None = None,
) -> str:
    """Post a GitHub Pull Request review with optional inline line-by-line comments."""
    token = os.getenv("GITHUB_TOKEN")
    if not token or token == "your_github_personal_access_token_here":
        return "Skipped: GITHUB_TOKEN not configured."

    if not inline_comments:
        return await post_pr_comment(owner, repo, pr_number, summary_body)

    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
    headers = _get_headers()
    payload = {
        "event": "COMMENT",
        "body": summary_body,
        "comments": inline_comments,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code == 422:
            fallback_msg = await post_pr_comment(owner, repo, pr_number, summary_body)
            return f"Inline review fallback (422): {fallback_msg}"
        if response.status_code == 404:
            return f"Error: PR #{pr_number} not found in {owner}/{repo}."
        if response.status_code in (401, 403):
            return (
                f"Error: GitHub API rejected review ({response.status_code}). "
                "Check GITHUB_TOKEN permissions."
            )
        response.raise_for_status()
        data = response.json()
        return (
            f"Posted PR review ({len(inline_comments)} inline) to {owner}/{repo}#{pr_number}: "
            f"{data.get('html_url', 'ok')}"
        )


if __name__ == "__main__":
    mcp.run(transport="stdio")
