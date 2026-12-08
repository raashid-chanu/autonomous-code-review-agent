from dataclasses import dataclass, field
import re
from app.agent.schemas import CodeReviewReport

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class ParsedDiff:
    files_changed: list[str] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0
    file_lines: dict[str, dict[int, tuple[str, str]]] = field(default_factory=dict)


def parse_unified_diff(raw_diff: str) -> ParsedDiff:
    """Parse a GitHub unified diff into per-file line maps and change counts."""
    parsed = ParsedDiff()
    if not raw_diff:
        return parsed

    current_file: str | None = None
    current_new_line = 0
    in_hunk = False

    for line in raw_diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current_file = None
                in_hunk = False
                continue
            current_file = target[2:] if target.startswith("b/") else target
            if current_file not in parsed.file_lines:
                parsed.file_lines[current_file] = {}
                parsed.files_changed.append(current_file)
            in_hunk = False
            continue

        if line.startswith("--- ") or line.startswith("diff --git "):
            in_hunk = False
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            current_new_line = int(hunk_match.group(1))
            in_hunk = True
            continue

        if not in_hunk or current_file is None:
            continue

        if line.startswith("+"):
            parsed.additions += 1
            parsed.file_lines[current_file][current_new_line] = ("+", line[1:])
            current_new_line += 1
        elif line.startswith("-"):
            parsed.deletions += 1
        elif line.startswith(" "):
            parsed.file_lines[current_file][current_new_line] = (" ", line[1:])
            current_new_line += 1

    return parsed


def extract_code_snippet(
    parsed: ParsedDiff,
    file_path: str,
    line_number: int | None,
    context_lines: int = 3,
) -> str | None:
    """Extract a numbered diff snippet for a file and optional target line."""
    lines_map = parsed.file_lines.get(file_path)
    if not lines_map:
        return None

    sorted_nums = sorted(lines_map.keys())
    if not sorted_nums:
        return None

    if line_number is not None and line_number in lines_map:
        selected = [
            num for num in sorted_nums
            if line_number - context_lines <= num <= line_number + context_lines
        ]
    else:
        added_nums = [num for num in sorted_nums if lines_map[num][0] == "+"]
        focus_nums = added_nums[:8] if added_nums else sorted_nums[:8]
        start, end = focus_nums[0], focus_nums[-1]
        selected = [num for num in sorted_nums if start - 1 <= num <= end + 1][:10]

    return "\n".join(
        f"{num:>4} | {lines_map[num][0]} {lines_map[num][1]}"
        for num in selected
    )


def enrich_report_with_diff(report: CodeReviewReport, raw_diff: str) -> ParsedDiff:
    """Attach verified code snippets and sanitize invalid line numbers on findings."""
    parsed = parse_unified_diff(raw_diff)
    for finding in report.findings:
        file_map = parsed.file_lines.get(finding.file_path)
        if finding.line_number is not None and (not file_map or finding.line_number not in file_map):
            finding.line_number = None
        finding.code_snippet = extract_code_snippet(
            parsed,
            finding.file_path,
            finding.line_number,
        )
    return parsed


def build_inline_comments(report: CodeReviewReport, raw_diff: str) -> list[dict[str, object]]:
    """Build GitHub Pull Request inline review comments for findings mapped to diff lines."""
    parsed = parse_unified_diff(raw_diff)
    comments: list[dict[str, object]] = []

    for finding in report.findings:
        if finding.line_number is None:
            continue
        file_map = parsed.file_lines.get(finding.file_path)
        if not file_map or finding.line_number not in file_map:
            continue

        body = (
            f"**[{finding.severity.upper()}] {finding.title}** (`{finding.category}`)\n\n"
            f"{finding.explanation}\n\n"
            f"**Suggested Fix:** {finding.suggested_fix}"
        )
        comments.append(
            {
                "path": finding.file_path,
                "line": finding.line_number,
                "side": "RIGHT",
                "body": body,
            }
        )

    return comments
