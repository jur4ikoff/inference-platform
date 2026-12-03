"""Seed account credentials and retrieve Prometheus samples inside the stand."""
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path("/results")
METRICS = {
    "cpu_cores": "platform_container_cpu_usage_seconds_total",
    "working_set_bytes": "platform_container_memory_working_set_bytes",
    "block_read_bytes_per_second": "platform_container_block_read_bytes_total",
    "block_write_bytes_per_second": "platform_container_block_write_bytes_total",
}


def response(url, *, data=None, timeout=15):
    body = None if data is None else json.dumps(data).encode()
    request = Request(url, data=body, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as result:
        return json.load(result)


def seed(reuse_count):
    accounts = json.loads(Path("/run/lab4/accounts.json").read_text())[int(reuse_count):]
    total = len(accounts)
    next_progress = time.monotonic() + 5
    for registered, account in enumerate(accounts, start=1):
        try:
            response("http://nginx/api/v1/auth/register", data={
                **account, "firstname": "Load", "lastname": "Developer",
                "email": f'{account["login"]}@example.test',
            })
        except HTTPError as error:
            raise SystemExit(f"Account fixture registration returned HTTP {error.code}") from None
        except (URLError, ValueError, KeyError):
            raise SystemExit("Account fixture registration failed") from None
        now = time.monotonic()
        if now >= next_progress or registered == total:
            print(f"Setup: registered {registered}/{total} test users", file=sys.stderr, flush=True)
            next_progress = now + 5


def collect():
    metadata = json.loads((ROOT / "metadata.json").read_text())
    phases = json.loads((ROOT / "phases.json").read_text())["phases"]
    if not phases:
        return
    start, end = phases[0]["start"], phases[-1]["end"]
    # A range vector returns the original scrape timestamps and values.
    seconds = int(end - start + 30)
    query_end = min(time.time(), end + 10)
    projects = [metadata["compose_project"], metadata.get("generator_project")]
    project_regex = "|".join(project for project in projects if project)
    data = {}
    for name, metric in METRICS.items():
        labels = f'{{compose_project=~"{project_regex}"}}'
        query = urlencode({"query": f"{metric}{labels}[{seconds}s]", "time": query_end})
        try:
            result = response(f"http://prometheus:9090/api/v1/query?{query}", timeout=60)
            if result["status"] != "success":
                raise ValueError("unsuccessful Prometheus query")
            data[name] = {"series": result["data"]["result"], "error": None}
        except (URLError, OSError, ValueError, KeyError) as error:
            data[name] = {"series": [], "error": type(error).__name__}
    (ROOT / "prometheus.json").write_text(json.dumps(data, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    {"seed": seed, "collect": collect}[sys.argv[1]](*sys.argv[2:])
