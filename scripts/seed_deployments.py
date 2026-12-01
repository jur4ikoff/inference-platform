# From the repository root: python3 scripts/seed_deployments.py --count 1000 --project inference-seed
"""Fill the local Compose database with repeatable inference-service records."""

import argparse
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "infra" / "postgres" / "seed_deployments.sql"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=20, help="number of fixture records to ensure")
    parser.add_argument("--project", default="inference-seed", help="project name reserved for these fixtures")
    args = parser.parse_args()
    if not 1 <= args.count <= 2_147_483_647:
        parser.error("--count must be a positive PostgreSQL integer")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", args.project):
        parser.error("--project must be a lowercase DNS label")

    command = [
        "docker", "compose", "-p", "inference-platform", "--project-directory", str(ROOT),
        "--env-file", "infra/.env", "-f", "infra/docker-compose.yaml", "exec", "-T", "postgres",
        "sh", "-c", 'exec psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"', "psql",
        "-v", "ON_ERROR_STOP=1", "-v", f"seed_project={args.project}",
        "-v", f"seed_count={args.count}", "-v", "seed_status=STOPPED", "-1", "-f", "-",
    ]
    return subprocess.run(command, cwd=ROOT, input=SQL.read_bytes()).returncode


if __name__ == "__main__":
    raise SystemExit(main())
