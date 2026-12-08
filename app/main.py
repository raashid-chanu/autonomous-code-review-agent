from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from app.api.reviews import router as reviews_router
from app.api.webhooks import router as webhooks_router

app = FastAPI(
    title="Autonomous Code Review Agent",
    description="AI-powered PR review agent for Python, FastAPI, and ML codebases.",
    version="0.2.0",
)

app.include_router(reviews_router)
app.include_router(webhooks_router)

_INDEX_HTML = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def frontend() -> HTMLResponse:
    return HTMLResponse(content=_INDEX_HTML)


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "autonomous-code-review-agent"}
