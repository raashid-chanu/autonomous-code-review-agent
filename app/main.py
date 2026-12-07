from fastapi import FastAPI

app = FastAPI(
    title="Autonomous Code Review Agent",
    description="AI-powered PR review agent for Python, FastAPI, and ML codebases.",
    version="0.1.0",
)


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "autonomous-code-review-agent"}
