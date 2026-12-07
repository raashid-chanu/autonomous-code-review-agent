import asyncio
from app.mcp_server.github_mcp import get_pr_diff, get_file_content


async def main() -> None:
    print("Testing get_pr_diff on fastapi/fastapi PR #1...")
    diff = await get_pr_diff("fastapi", "fastapi", 1)
    print(f"Diff length: {len(diff)} characters")
    print("Preview:\n", diff[:300])
    print("-" * 50)

    print("Testing get_file_content on fastapi/fastapi README.md...")
    content = await get_file_content("fastapi", "fastapi", "README.md", ref="master")
    print(f"File length: {len(content)} characters")
    print("Preview:\n", content[:200])


if __name__ == "__main__":
    asyncio.run(main())
