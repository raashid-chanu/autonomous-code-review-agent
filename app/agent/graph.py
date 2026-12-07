from app.agent.nodes import analyze_code_node, fetch_diff_node
from app.agent.state import ReviewState


class ReviewWorkflow:
    """Lightweight async state-machine workflow for PR code review."""

    async def ainvoke(self, initial_state: ReviewState) -> ReviewState:
        state: ReviewState = dict(initial_state)  # type: ignore[assignment]

        # Node 1: Fetch PR diff via GitHub MCP tool
        fetch_update = await fetch_diff_node(state)
        state.update(fetch_update)  # type: ignore[arg-type]

        # Conditional edge: short-circuit on fetch error
        if state.get("error"):
            return state

        # Node 2: Analyze diff with Gemini and validate Pydantic schema
        analyze_update = await analyze_code_node(state)
        state.update(analyze_update)  # type: ignore[arg-type]

        return state


review_graph = ReviewWorkflow()
