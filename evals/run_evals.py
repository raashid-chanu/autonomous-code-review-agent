import asyncio
import json
import time
from pathlib import Path
from app.agent.diff_utils import compute_pipeline_action
from app.agent.nodes import analyze_code_node


async def run_evaluations() -> None:
    dataset_path = Path("evals/dataset.json")
    cases = json.loads(dataset_path.read_text(encoding="utf-8-sig"))

    tp = fp = tn = fn = 0
    category_hits = 0
    total_buggy = 0
    latencies: list[int] = []

    print(f"Running evaluation suite on {len(cases)} golden PR cases...\n")

    semaphore = asyncio.Semaphore(4)

    async def _eval_one(idx: int, case: dict) -> dict:
        async with semaphore:
            start = time.perf_counter()
            result = await analyze_code_node(
                {
                    "owner": "eval-org",
                    "repo": "eval-repo",
                    "pr_number": idx,
                    "raw_diff": case["diff"],
                    "review_report": None,
                    "error": None,
                }
            )
            latency_ms = int((time.perf_counter() - start) * 1000)
            return {"case": case, "result": result, "latency_ms": latency_ms}

    outcomes = await asyncio.gather(*(_eval_one(idx, case) for idx, case in enumerate(cases, start=1)))

    for outcome in outcomes:
        case = outcome["case"]
        result = outcome["result"]
        latency_ms = outcome["latency_ms"]
        latencies.append(latency_ms)

        if result.get("error") or not result.get("review_report"):
            print(f"[ERROR] {case['id']}: {result.get('error')}")
            continue

        report = result["review_report"]
        action = compute_pipeline_action(report)
        predicted_flag = len(report.findings) > 0
        expected_flag = case["should_flag"]

        if expected_flag and predicted_flag:
            tp += 1
            status = "TP (PASS)"
        elif not expected_flag and not predicted_flag:
            tn += 1
            status = "TN (PASS)"
        elif not expected_flag and predicted_flag:
            fp += 1
            status = "FP (FAIL)"
        else:
            fn += 1
            status = "FN (FAIL)"

        found_categories = [f.category for f in report.findings]
        if expected_flag:
            total_buggy += 1
            if case["expected_category"] in found_categories:
                category_hits += 1

        print(
            f"[{status}] {case['id']} | action={action.upper()} | latency={latency_ms}ms | "
            f"findings={len(report.findings)} | categories={found_categories}"
        )

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    fpr = fp / (fp + tn) if (fp + tn) else 0.0
    avg_latency = int(sum(latencies) / len(latencies)) if latencies else 0

    print("\n================ EVALUATION SUMMARY ================")
    print(f"TP: {tp} | TN: {tn} | FP: {fp} | FN: {fn}")
    print(f"Precision:          {precision:.2%}")
    print(f"Recall:             {recall:.2%}")
    print(f"F1 Score:           {f1:.2%}")
    print(f"False Positive Rate:{fpr:.2%}")
    print(f"Category Accuracy:  {category_hits}/{total_buggy}")
    print(f"Avg Latency:        {avg_latency} ms")
    print("====================================================")


if __name__ == "__main__":
    asyncio.run(run_evaluations())
