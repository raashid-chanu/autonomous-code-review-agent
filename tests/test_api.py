import asyncio
import hashlib
import hmac
import json
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from app.agent.schemas import CodeFinding, CodeReviewReport
from app.api.webhooks import clear_delivery_cache, format_review_comment
from app.main import app
from app.mcp_server.github_mcp import post_pr_comment

client = TestClient(app)


def _sign_payload(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _sample_report() -> CodeReviewReport:
    return CodeReviewReport(
        summary="Found a SQL injection vulnerability in the user lookup endpoint.",
        risk_level="high",
        findings=[
            CodeFinding(
                file_path="app/db/queries.py",
                severity="critical",
                category="security",
                title="Unsanitized SQL string interpolation",
                explanation="Interpolating user input directly into SQL allows arbitrary query execution.",
                suggested_fix="Use parameterized SQL queries instead of f-strings.",
            )
        ],
    )


def test_root_serves_frontend_and_docs_available() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Autonomous Code Review Agent" in response.text
    assert "/api/v1/reviews/analyze" in response.text

    docs_response = client.get("/docs")
    assert docs_response.status_code == 200


def test_health_check() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "autonomous-code-review-agent",
    }


def test_analyze_pull_request_success(monkeypatch) -> None:
    report = _sample_report()
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 12,
            "raw_diff": "diff --git a/app/db/queries.py b/app/db/queries.py",
            "review_report": report,
            "error": None,
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)

    response = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "backend", "pr_number": 12},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["owner"] == "acme"
    assert data["repo"] == "backend"
    assert data["pr_number"] == 12
    assert isinstance(data["latency_ms"], int)
    assert data["latency_ms"] >= 0
    assert data["report"]["risk_level"] == "high"
    assert len(data["report"]["findings"]) == 1
    assert data["report"]["findings"][0]["category"] == "security"
    mock_ainvoke.assert_awaited_once()


def test_analyze_pull_request_error_returns_502(monkeypatch) -> None:
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 999,
            "raw_diff": "",
            "review_report": None,
            "error": "Error: PR #999 not found in acme/backend.",
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)

    response = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "backend", "pr_number": 999},
    )

    assert response.status_code == 502
    assert "PR #999 not found" in response.json()["detail"]


def test_github_webhook_rejects_invalid_and_missing_signatures(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "webhook-test-secret")
    body = json.dumps({"action": "opened"}).encode("utf-8")

    missing_sig_resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "Content-Type": "application/json"},
    )
    assert missing_sig_resp.status_code == 401

    invalid_sig_resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": "sha256=deadbeef",
            "Content-Type": "application/json",
        },
    )
    assert invalid_sig_resp.status_code == 401


def test_github_webhook_ignores_non_pull_request_events(monkeypatch) -> None:
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    body = json.dumps({"zen": "Design for failure."}).encode("utf-8")
    sig = _sign_payload(body, secret)

    response = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": sig,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


def test_github_webhook_queues_valid_opened_pr_and_posts_comment(monkeypatch) -> None:
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    report = _sample_report()
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 42,
            "raw_diff": "diff",
            "review_report": report,
            "error": None,
        }
    )
    mock_post_comment = AsyncMock(
        return_value="Posted comment to acme/backend#42: https://github.com/acme/backend/pull/42#issuecomment-1"
    )
    monkeypatch.setattr("app.api.webhooks.review_graph.ainvoke", mock_ainvoke)
    monkeypatch.setattr("app.api.webhooks.post_pr_comment", mock_post_comment)

    payload = {
        "action": "opened",
        "repository": {
            "name": "backend",
            "owner": {"login": "acme"},
        },
        "pull_request": {"number": 42},
    }
    body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(body, secret)

    response = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": sig,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"status": "queued", "pr": "acme/backend#42"}
    mock_ainvoke.assert_awaited_once()
    mock_post_comment.assert_awaited_once()
    posted_args = mock_post_comment.await_args.args
    assert posted_args[0] == "acme"
    assert posted_args[1] == "backend"
    assert posted_args[2] == 42
    assert "Unsanitized SQL string interpolation" in posted_args[3]


def test_format_review_comment_empty_findings() -> None:
    report = CodeReviewReport(
        summary="Clean refactor with proper async handling and tests.",
        risk_level="low",
        findings=[],
    )

    markdown = format_review_comment(report)

    assert "## Autonomous Code Review" in markdown
    assert "`LOW`" in markdown
    assert "Clean refactor with proper async handling and tests." in markdown
    assert "No actionable issues found." in markdown


def test_format_review_comment_with_findings() -> None:
    report = _sample_report()

    markdown = format_review_comment(report)

    assert "## Autonomous Code Review" in markdown
    assert "`HIGH`" in markdown
    assert "[CRITICAL] Unsanitized SQL string interpolation" in markdown
    assert "`security`" in markdown
    assert "`app/db/queries.py`" in markdown
    assert "Interpolating user input directly into SQL allows arbitrary query execution." in markdown
    assert "Use parameterized SQL queries instead of f-strings." in markdown


def test_post_pr_comment_skips_when_token_not_configured(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    result_missing = asyncio.run(post_pr_comment("acme", "backend", 1, "Review body"))
    assert result_missing == "Skipped: GITHUB_TOKEN not configured."

    monkeypatch.setenv("GITHUB_TOKEN", "your_github_personal_access_token_here")
    result_placeholder = asyncio.run(post_pr_comment("acme", "backend", 1, "Review body"))
    assert result_placeholder == "Skipped: GITHUB_TOKEN not configured."


def test_github_webhook_deduplicates_repeated_delivery_id(monkeypatch) -> None:
    clear_delivery_cache()
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    report = _sample_report()
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 77,
            "raw_diff": "diff",
            "review_report": report,
            "error": None,
        }
    )
    mock_post_comment = AsyncMock(return_value="Posted comment")
    monkeypatch.setattr("app.api.webhooks.review_graph.ainvoke", mock_ainvoke)
    monkeypatch.setattr("app.api.webhooks.post_pr_comment", mock_post_comment)

    payload = {
        "action": "opened",
        "repository": {"name": "backend", "owner": {"login": "acme"}},
        "pull_request": {"number": 77},
    }
    body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(body, secret)
    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "delivery-uuid-001",
        "X-Hub-Signature-256": sig,
        "Content-Type": "application/json",
    }

    first = client.post("/api/v1/webhooks/github", content=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"status": "queued", "pr": "acme/backend#77"}

    second = client.post("/api/v1/webhooks/github", content=body, headers=headers)
    assert second.status_code == 200
    assert second.json() == {"status": "duplicate", "delivery_id": "delivery-uuid-001"}

    mock_ainvoke.assert_awaited_once()
    mock_post_comment.assert_awaited_once()


def test_github_webhook_invalid_signature_does_not_poison_delivery_cache(monkeypatch) -> None:
    clear_delivery_cache()
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 88,
            "raw_diff": "diff",
            "review_report": _sample_report(),
            "error": None,
        }
    )
    mock_post_comment = AsyncMock(return_value="Posted comment")
    monkeypatch.setattr("app.api.webhooks.review_graph.ainvoke", mock_ainvoke)
    monkeypatch.setattr("app.api.webhooks.post_pr_comment", mock_post_comment)

    body = json.dumps(
        {
            "action": "synchronize",
            "repository": {"name": "backend", "owner": {"login": "acme"}},
            "pull_request": {"number": 88},
        }
    ).encode("utf-8")

    bad_resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-uuid-002",
            "X-Hub-Signature-256": "sha256=badsignature",
            "Content-Type": "application/json",
        },
    )
    assert bad_resp.status_code == 401

    good_resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-uuid-002",
            "X-Hub-Signature-256": _sign_payload(body, secret),
            "Content-Type": "application/json",
        },
    )
    assert good_resp.status_code == 200
    assert good_resp.json()["status"] == "queued"
    mock_ainvoke.assert_awaited_once()


def test_github_webhook_rejects_malformed_payload_with_400(monkeypatch) -> None:
    clear_delivery_cache()
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    bad_json = b"{not-valid-json"
    resp_json = client.post(
        "/api/v1/webhooks/github",
        content=bad_json,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign_payload(bad_json, secret),
            "Content-Type": "application/json",
        },
    )
    assert resp_json.status_code == 400

    incomplete = json.dumps({"action": "opened"}).encode("utf-8")
    resp_missing = client.post(
        "/api/v1/webhooks/github",
        content=incomplete,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign_payload(incomplete, secret),
            "Content-Type": "application/json",
        },
    )
    assert resp_missing.status_code == 400
