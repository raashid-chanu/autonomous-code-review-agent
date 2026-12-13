import asyncio
import hashlib
import hmac
import json
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
import pytest
from app.agent.diff_utils import (
    build_inline_comments,
    compute_pipeline_action,
    derive_rule_id,
    enrich_report_with_diff,
    parse_unified_diff,
    prepare_diff_for_review,
)
from app.agent.nodes import analyze_code_node
from app.agent.schemas import CodeFinding, CodeReviewReport
from app.api.store import clear_finding_feedback, clear_rate_limits, clear_review_history
from app.api.webhooks import clear_delivery_cache, format_review_comment
from app.main import app
from app.mcp_server.github_mcp import post_pr_comment, post_pr_review

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_stores() -> None:
    clear_delivery_cache()
    clear_rate_limits()
    clear_review_history()
    clear_finding_feedback()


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


def test_parse_unified_diff_enrich_and_inline_comments() -> None:
    sample_diff = (
        "diff --git a/app/db/queries.py b/app/db/queries.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/app/db/queries.py\n"
        "+++ b/app/db/queries.py\n"
        "@@ -10,2 +10,3 @@ def fetch_user(cursor, user_id):\n"
        "     # lookup user\n"
        "+    cursor.execute(f'SELECT * FROM users WHERE id = {user_id}')\n"
        "     return cursor.fetchone()\n"
    )
    parsed = parse_unified_diff(sample_diff)
    assert parsed.files_changed == ["app/db/queries.py"]
    assert parsed.additions == 1
    assert parsed.deletions == 0
    assert 11 in parsed.file_lines["app/db/queries.py"]

    report = CodeReviewReport(
        summary="SQL injection detected.",
        risk_level="high",
        findings=[
            CodeFinding(
                file_path="app/db/queries.py",
                line_number=11,
                severity="critical",
                category="security",
                title="Unsanitized SQL interpolation",
                explanation="User input is interpolated directly into SQL.",
                suggested_fix="Use parameterized queries.",
            ),
            CodeFinding(
                file_path="app/db/queries.py",
                line_number=999,
                severity="low",
                category="style",
                title="Out-of-diff line",
                explanation="Line does not exist in diff.",
                suggested_fix="Ignore.",
            ),
        ],
    )

    enrich_report_with_diff(report, sample_diff)
    assert report.findings[0].line_number == 11
    assert "cursor.execute" in (report.findings[0].code_snippet or "")
    assert report.findings[1].line_number is None

    inline = build_inline_comments(report, sample_diff)
    assert len(inline) == 1
    assert inline[0]["path"] == "app/db/queries.py"
    assert inline[0]["line"] == 11
    assert inline[0]["side"] == "RIGHT"


def test_analyze_records_history_and_diff_stats(monkeypatch) -> None:
    sample_diff = (
        "--- a/app/main.py\n"
        "+++ b/app/main.py\n"
        "@@ -1,1 +1,2 @@\n"
        " app = FastAPI()\n"
        "+print('hello')\n"
    )
    report = _sample_report()
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "api",
            "pr_number": 5,
            "raw_diff": sample_diff,
            "review_report": report,
            "error": None,
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)

    resp = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "api", "pr_number": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["diff_stats"] == {
        "files_changed": 1,
        "additions": 1,
        "deletions": 0,
        "renamed_files": 0,
        "skipped_generated_files": 0,
        "truncated": False,
    }

    hist = client.get("/api/v1/reviews/history?limit=5")
    assert hist.status_code == 200
    items = hist.json()["items"]
    assert len(items) == 1
    assert items[0]["owner"] == "acme"
    assert items[0]["repo"] == "api"
    assert items[0]["pr_number"] == 5
    assert items[0]["source"] == "api"


def test_analyze_rate_limit_returns_429(monkeypatch) -> None:
    monkeypatch.setenv("ANALYZE_RATE_LIMIT_PER_MIN", "2")
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "api",
            "pr_number": 1,
            "raw_diff": "",
            "review_report": _sample_report(),
            "error": None,
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)

    for _ in range(2):
        ok_resp = client.post(
            "/api/v1/reviews/analyze",
            json={"owner": "acme", "repo": "api", "pr_number": 1},
        )
        assert ok_resp.status_code == 200

    limited = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "api", "pr_number": 1},
    )
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_github_webhook_posts_inline_review_when_lines_match(monkeypatch) -> None:
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    sample_diff = (
        "--- a/app/db/queries.py\n"
        "+++ b/app/db/queries.py\n"
        "@@ -10,1 +10,2 @@\n"
        " def f():\n"
        "+    cursor.execute(f'SELECT {x}')\n"
    )
    report = CodeReviewReport(
        summary="Inline issue found.",
        risk_level="high",
        findings=[
            CodeFinding(
                file_path="app/db/queries.py",
                line_number=11,
                severity="critical",
                category="security",
                title="SQL injection",
                explanation="Unsafe interpolation.",
                suggested_fix="Parameterize.",
            )
        ],
    )
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 99,
            "raw_diff": sample_diff,
            "review_report": report,
            "error": None,
        }
    )
    mock_post_review = AsyncMock(return_value="Posted PR review (1 inline)")
    monkeypatch.setattr("app.api.webhooks.review_graph.ainvoke", mock_ainvoke)
    monkeypatch.setattr("app.api.webhooks.post_pr_review", mock_post_review)

    body = json.dumps(
        {
            "action": "opened",
            "repository": {"name": "backend", "owner": {"login": "acme"}},
            "pull_request": {"number": 99},
        }
    ).encode("utf-8")
    resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-inline-1",
            "X-Hub-Signature-256": _sign_payload(body, secret),
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    mock_post_review.assert_awaited_once()
    inline_arg = mock_post_review.await_args.args[4]
    assert len(inline_arg) == 1
    assert inline_arg[0]["line"] == 11


def test_post_pr_review_falls_back_to_comment_on_422(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "example-token-for-unit-test")

    class _MockResponse:
        status_code = 422

    class _MockClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return _MockResponse()

    mock_fallback = AsyncMock(return_value="Posted fallback comment")
    monkeypatch.setattr("app.mcp_server.github_mcp.httpx.AsyncClient", lambda **kw: _MockClient())
    monkeypatch.setattr("app.mcp_server.github_mcp.post_pr_comment", mock_fallback)

    result = asyncio.run(
        post_pr_review(
            "acme",
            "backend",
            1,
            "Summary body",
            [{"path": "app/main.py", "line": 5, "side": "RIGHT", "body": "Fix"}],
        )
    )
    assert "Inline review fallback (422)" in result
    mock_fallback.assert_awaited_once()


def test_prepare_diff_filters_renames_generated_and_budgets_huge_diffs() -> None:
    lock_body = "\n".join(f"+pkg-{i} = '1.0.0'" for i in range(150))
    huge_diff = (
        "diff --git a/app/old.py b/app/new.py\n"
        "similarity index 100%\n"
        "rename from app/old.py\n"
        "rename to app/new.py\n"
        "diff --git a/uv.lock b/uv.lock\n"
        "--- a/uv.lock\n"
        "+++ b/uv.lock\n"
        "@@ -1,1 +1,151 @@\n"
        f"{lock_body}\n"
        "diff --git a/app/proto/events_pb2.py b/app/proto/events_pb2.py\n"
        "--- a/app/proto/events_pb2.py\n"
        "+++ b/app/proto/events_pb2.py\n"
        "@@ -1,1 +1,2 @@\n"
        "+# Generated by the protocol buffer compiler. DO NOT EDIT!\n"
        "diff --git a/app/orders.py b/app/orders.py\n"
        "--- a/app/orders.py\n"
        "+++ b/app/orders.py\n"
        "@@ -1,1 +1,3 @@\n"
        "+cursor.execute(f'SELECT * FROM orders WHERE id={order_id}')\n"
    )

    filtered, parsed = prepare_diff_for_review(huge_diff, max_chars=800)
    assert parsed.renamed_files == ["app/old.py -> app/new.py"]
    assert "uv.lock" in parsed.skipped_generated_files
    assert "app/proto/events_pb2.py" in parsed.skipped_generated_files
    assert "cursor.execute" in filtered
    assert "pkg-149" not in filtered


def test_analyze_code_node_short_circuits_on_only_renames_and_generated(monkeypatch) -> None:
    def _fail_if_called(*args, **kwargs):
        raise AssertionError("Gemini client should not be called for pure renames/generated diffs")

    monkeypatch.setattr("app.agent.nodes.genai.Client", _fail_if_called)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-unit-test")

    diff_only_noise = (
        "diff --git a/app/old.py b/app/new.py\n"
        "similarity index 100%\n"
        "rename from app/old.py\n"
        "rename to app/new.py\n"
        "diff --git a/uv.lock b/uv.lock\n"
        "--- a/uv.lock\n"
        "+++ b/uv.lock\n"
        "@@ -1,1 +1,2 @@\n"
        "+version = '2.0'\n"
    )
    result = asyncio.run(
        analyze_code_node(
            {
                "owner": "acme",
                "repo": "api",
                "pr_number": 10,
                "raw_diff": diff_only_noise,
                "review_report": None,
                "error": None,
            }
        )
    )
    assert result["error"] is None
    assert result["review_report"].risk_level == "low"
    assert result["review_report"].findings == []


def test_compute_pipeline_action_and_api_response(monkeypatch) -> None:
    clean = CodeReviewReport(summary="Clean", risk_level="low", findings=[])
    assert compute_pipeline_action(clean) == "pass"

    warn_report = CodeReviewReport(
        summary="Minor perf issue",
        risk_level="medium",
        findings=[
            CodeFinding(
                file_path="app/routes.py",
                severity="medium",
                category="performance",
                title="Sync call",
                explanation="Slow",
                suggested_fix="Use async",
            )
        ],
    )
    assert compute_pipeline_action(warn_report) == "warn"
    assert compute_pipeline_action(_sample_report()) == "block"

    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "api",
            "pr_number": 12,
            "raw_diff": "",
            "review_report": warn_report,
            "error": None,
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)
    resp = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "api", "pr_number": 12},
    )
    assert resp.status_code == 200
    assert resp.json()["pipeline_action"] == "warn"


def test_webhook_quiet_on_pass_stays_silent(monkeypatch) -> None:
    secret = "webhook-test-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("WEBHOOK_QUIET_ON_PASS", "true")

    clean_report = CodeReviewReport(summary="Looks good.", risk_level="low", findings=[])
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "backend",
            "pr_number": 55,
            "raw_diff": "",
            "review_report": clean_report,
            "error": None,
        }
    )
    mock_post_comment = AsyncMock(return_value="Posted")
    monkeypatch.setattr("app.api.webhooks.review_graph.ainvoke", mock_ainvoke)
    monkeypatch.setattr("app.api.webhooks.post_pr_comment", mock_post_comment)

    body = json.dumps(
        {
            "action": "opened",
            "repository": {"name": "backend", "owner": {"login": "acme"}},
            "pull_request": {"number": 55},
        }
    ).encode("utf-8")
    resp = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-quiet-pass",
            "X-Hub-Signature-256": _sign_payload(body, secret),
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    mock_ainvoke.assert_awaited_once()
    mock_post_comment.assert_not_awaited()


def test_finding_feedback_and_calibration_metrics(monkeypatch) -> None:
    rule_slug = derive_rule_id("performance", "Blocking sync HTTP call")
    assert rule_slug == "performance.blocking_sync_http_call"

    # Verify /analyze assigns deterministic rule_id on findings
    mock_ainvoke = AsyncMock(
        return_value={
            "owner": "acme",
            "repo": "api",
            "pr_number": 7,
            "raw_diff": "",
            "review_report": _sample_report(),
            "error": None,
        }
    )
    monkeypatch.setattr("app.api.reviews.review_graph.ainvoke", mock_ainvoke)
    analyze_resp = client.post(
        "/api/v1/reviews/analyze",
        json={"owner": "acme", "repo": "api", "pr_number": 7},
    )
    assert analyze_resp.status_code == 200
    assert (
        analyze_resp.json()["report"]["findings"][0]["rule_id"]
        == "security.unsanitized_sql_string_interpolation"
    )

    events = [
        {
            "owner": "acme",
            "repo": "api",
            "pr_number": 7,
            "severity": "critical",
            "category": "security",
            "title": "Unsanitized SQL string interpolation",
            "status": "accepted",
        },
        {
            "owner": "acme",
            "repo": "api",
            "pr_number": 8,
            "severity": "medium",
            "category": "performance",
            "title": "Blocking sync HTTP call",
            "status": "dismissed",
            "reason": "needs_context",
        },
        {
            "owner": "acme",
            "repo": "api",
            "pr_number": 9,
            "severity": "low",
            "category": "performance",
            "title": "Blocking sync HTTP call",
            "status": "dismissed",
            "reason": "needs_context",
        },
        {
            "owner": "acme",
            "repo": "api",
            "pr_number": 10,
            "severity": "low",
            "category": "style",
            "title": "Unused helper",
            "status": "accepted",
        },
        {
            "owner": "acme",
            "repo": "api",
            "pr_number": 11,
            "severity": "medium",
            "category": "bug",
            "title": "Missing null guard",
            "status": "accepted",
        },
    ]

    for ev in events:
        fb_resp = client.post("/api/v1/reviews/feedback", json=ev)
        assert fb_resp.status_code == 200
        assert fb_resp.json()["status"] == "recorded"

    metrics_resp = client.get("/api/v1/reviews/metrics")
    assert metrics_resp.status_code == 200
    m = metrics_resp.json()

    assert m["total_feedback"] == 5
    assert m["dismissed_count"] == 2
    assert m["overall_dismissal_rate"] == 0.4
    assert m["medium_low_total"] == 4
    assert m["medium_low_dismissed"] == 2
    assert m["medium_low_dismissal_rate"] == 0.5
    assert m["by_severity"]["critical"]["dismissal_rate"] == 0.0

    top_cluster = m["clustered_rules"][0]
    assert top_cluster["rule_id"] == "performance.blocking_sync_http_call"
    assert top_cluster["dismissed"] == 2
    assert top_cluster["dismissal_rate"] == 1.0
    assert top_cluster["needs_context_flag"] is True
    assert top_cluster["top_reasons"] == {"needs_context": 2}
