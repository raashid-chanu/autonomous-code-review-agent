import asyncio
import json
from app.agent.graph import review_graph


async def main() -> None:
    print("Running LangGraph Code Review Agent on fastapi/fastapi PR #1...")
    result = await review_graph.ainvoke(
        {
            "owner": "fastapi",
            "repo": "fastapi",
            "pr_number": 1,
            "raw_diff": "",
            "review_report": None,
            "error": None,
        }
    )

    if result.get("error"):
        print("ERROR:", result["error"])
        return

    report = result["review_report"]
    print("\n=== STRUCTURED REVIEW REPORT ===")
    print(json.dumps(report.model_dump(), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
