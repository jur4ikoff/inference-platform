"""Shared definitions for load decisions and evidence."""
import json
import math
from pathlib import Path


BUSINESS = {"model_list", "model_create"}
PERCENTILES = (50, 75, 90, 95, 99)


def read_jsonl(path):
    if Path(path).exists():
        with Path(path).open() as source:
            yield from map(json.loads, source)


def percentile(values, rank):
    """Use the nearest-rank empirical percentile."""
    if not values:
        return None
    return sorted(values)[math.ceil(len(values) * rank / 100) - 1]


def stability(requests, *, min_business, min_operation, max_p95_ms, max_errors):
    successful = {
        op: [r["duration_ms"] for r in requests if r["operation"] == op and r["outcome"] == "success"]
        for op in sorted(BUSINESS)
    }
    p95 = {op: percentile(samples, 95) for op, samples in successful.items()}
    business = sum(r["operation"] in BUSINESS for r in requests)
    error_count = sum(r["outcome"] == "unexpected" for r in requests)
    errors = error_count / len(requests) if requests else None
    enough = business >= min_business and all(len(s) >= min_operation for s in successful.values())
    breaches = [
        f"{op}_p95>{max_p95_ms:g}ms" for op, value in p95.items()
        if len(successful[op]) >= min_operation and value > max_p95_ms
    ]
    if len(requests) >= max(min_operation, min_business) and errors >= max_errors:
        breaches.append(f"unexpected_error_rate>={max_errors:.2%}")
    if breaches:
        status = "degraded"
    elif enough:
        status = "stable"
    else:
        status = "insufficient_samples"
    return {
        "status": status, "breaches": breaches, "attempted_http": len(requests), "attempted_business": business,
        "success_samples": {op: len(samples) for op, samples in successful.items()},
        "p95_ms": p95, "unexpected_errors": error_count, "unexpected_error_rate": errors,
        "timeouts": sum(r["failure"] == "timeout" for r in requests),
        "server_errors": sum(r["status"] >= 500 for r in requests),
    }


def within(record, start, end):
    return record["start"] >= start and record["end"] < end


def throughput(requests, journeys, seconds):
    return {
        "http_attempts": len(requests),
        "http_success": sum(r["outcome"] == "success" for r in requests),
        "model_creates": sum(r["operation"] == "model_create" and r["outcome"] == "success" for r in requests),
        "expected_rejections": sum(r["outcome"] == "expected_rejection" for r in requests),
        "unexpected_errors": sum(r["outcome"] == "unexpected" for r in requests),
        "completed_journeys": sum(j["outcome"] != "incomplete" for j in journeys),
        "successful_journeys": sum(j["outcome"] == "success" for j in journeys),
        "incomplete_journeys": sum(j["outcome"] == "incomplete" for j in journeys),
    } | {"seconds": seconds}
