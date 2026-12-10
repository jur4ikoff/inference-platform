"""Run Lab 4 load profiles against the main Compose stack."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from uuid import UUID

from measurement import read_jsonl
from report import publish, publish_suite


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "infra" / "testing"))
from run_test_pipeline import TestPipeline, interrupt


RAMP_START_USERS = 100
RAMP_STEP_USERS = 100
RAMP_MAX_USERS = 2500
RAMP_INTERVAL_SECONDS = 20
RAMP_SPAWN_RATE = 15

STRESS_BASE_USERS = 100  # Пользователей при обычной нагрузке.
STRESS_PEAK_USERS = 2500  # Всего пользователей на пике.
STRESS_BASE_SECONDS = 60  # Сколько секунд держать обычную нагрузку.
STRESS_PEAK_SECONDS = 60  # Сколько секунд держать пиковую нагрузку.
STRESS_RECOVERY_SECONDS = 60  # Сколько секунд держать обычную нагрузку после пика.

INITIAL_MODELS = 100
WARMUP_SECONDS = 30
MIN_OPERATION_SAMPLES = 20
MAX_P95_MS = 500
MAX_ERROR_RATE = 0.01
REQUEST_TIMEOUT_SECONDS = 10
REACH_TIMEOUT_SECONDS = 90
RPS_WINDOW_SECONDS = 10
RANDOM_SEED = 2026

LOGIN_WAIT_SECONDS = (0, 2)
REQUEST_WAIT_SECONDS = (0.9, 1.1)  # 0,9 секунды плюс случайный разброс до 0,2 секунды.

PLATFORM = "inference-platform"
COMPOSE = ("compose", "-p", PLATFORM, "--project-directory", str(ROOT),
           "--env-file", "infra/.env", "-f", "infra/docker-compose.yaml")
MONITORING = {"loki", "alloy", "tempo", "prometheus", "otel-collector", "grafana", "observability-service"}
LOCUST_FILES = ("measurement.py", "workload.py", "stand_client.py")
ENDURANCE_MIX = {"endurance-0": 0, "endurance-10": 2, "endurance-20": 4}
DEFAULT_STANDALONE_USERS = 10
DEFAULT_SPAWN_RATE = 20
ACCOUNT_POOL = HERE / ".lab4-accounts"
MODEL_SPEC = {"provider_type": "HUGGING_FACE", "provider_hugging_face": {"repo": "ggml-org/tiny-llamas"}}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def docker(*args, **options):
    options.setdefault("check", True)
    return subprocess.run(["docker", *args], cwd=ROOT, text=True, **options)


def docker_json(*args):
    return json.loads(docker(*args, capture_output=True).stdout)


def cpu_indices(text):
    indices = set()
    for part in text.split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not match:
            raise ValueError(f"Invalid CPU set {text}")
        first = int(match[1])
        last = int(match[2]) if match[2] else first
        if last < first or last > 65535:
            raise ValueError(f"Invalid CPU range {part}")
        indices.update(range(first, last + 1))
    return indices


class Stand:
    def __init__(self, project, results, account_file, generator_cpus):
        self.project = project
        self.evidence = results
        self.account_file = account_file
        self.generator_cpus = generator_cpus
        self.locust_name = f"{project}-locust"
        self.project_seed_started = False

    def sql(self, statement):
        return docker(
            *COMPOSE, "exec", "-T", "postgres", "sh", "-c",
            'exec psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f -',
            input=statement, capture_output=True,
        ).stdout

    def setup(self):
        options = ["--cpuset-cpus", self.generator_cpus] if self.generator_cpus else []
        mounts = [
            f"{self.evidence}:/results", f"{self.account_file}:/run/lab4/accounts.json:ro",
            *(f"{HERE / name}:/opt/lab4/{name}:ro" for name in LOCUST_FILES),
        ]
        for mount in mounts:
            options.extend(("-v", mount))
        docker(
            "run", "--rm", "-d", "--name", self.locust_name, "--network", f"{PLATFORM}_default",
            "--label", f"com.docker.compose.project={self.project}",
            "--label", "com.docker.compose.service=locust",
            "--cpus", "1", "--memory", "1g", "--user", f"{os.getuid()}:{os.getgid()}",
            "--workdir", "/opt/lab4", "--entrypoint", "python", *options,
            "locustio/locust:2.32.10", "-c", "import time; time.sleep(86400)",
            stdout=subprocess.DEVNULL,
        )

    def locust(self, *args, **options):
        return docker("exec", self.locust_name, "python", "-u", *args, **options)

    def account_ids(self, accounts):
        logins = ", ".join(f"'{account['login']}'" for account in accounts)
        rows = self.sql(f"""
SELECT login, id FROM users
WHERE login IN ({logins}) AND email = login || '@example.test' AND platform_role = 'user';
""")
        return {login: str(UUID(uid)) for login, uid in (line.split("|") for line in rows.splitlines())}

    def prepare_accounts(self, count):
        ACCOUNT_POOL.mkdir(mode=0o700, exist_ok=True)
        with (ACCOUNT_POOL / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pool_file = ACCOUNT_POOL / "accounts.json"
            pool = json.loads(pool_file.read_text()) if pool_file.exists() else []
            if not isinstance(pool, list) or any(
                not isinstance(account, dict)
                or account.keys() != {"login", "password"}
                or not isinstance(account.get("login"), str)
                or not re.fullmatch(r"labdev[a-f0-9]{12}-[0-9]+", account["login"])
                or not isinstance(account.get("password"), str)
                or not account["password"]
                for account in pool
            ) or len(pool) != len({account["login"] for account in pool}):
                raise ValueError("Invalid Lab 4 account pool")
            if len(pool) < count:
                prefix = "labdev" + secrets.token_hex(6)
                pool.extend({"login": f"{prefix}-{index}", "password": secrets.token_urlsafe(27)}
                            for index in range(len(pool), count))
                # Save credentials before sending registrations so a retry can reuse partial progress.
                with tempfile.TemporaryDirectory(dir=ACCOUNT_POOL) as directory:
                    staged = Path(directory) / "accounts.json"
                    staged.touch(mode=0o600)
                    write_json(staged, pool)
                    staged.replace(pool_file)

            selected = pool[:count]
            ids = self.account_ids(selected)
            reusable = [account for account in selected if account["login"] in ids]
            missing = [account for account in selected if account["login"] not in ids]
            write_json(self.account_file, reusable + missing)
            print(f"Setup: reusing {len(reusable)}/{count} test users", flush=True)
            if missing:
                print(f"Setup: registering {len(missing)} new test users", flush=True)
                try:
                    self.locust("stand_client.py", "seed", str(len(reusable)))
                except BaseException:
                    self.stop()
                    raise
                ids = self.account_ids(selected)
            if len(ids) != count:
                raise RuntimeError("Account pool registration count differs from the configuration")
            return ids, len(missing)

    def seed(self, model_count, expected_accounts):
        accounts, registered = self.prepare_accounts(expected_accounts)
        self.project_seed_started = True
        print(f"Setup: creating the test project with {model_count} models", flush=True)
        users = ", ".join(f"('{uid}'::uuid)" for uid in accounts.values())
        fixture_owner = next(iter(accounts))
        self.sql(f"""
BEGIN;
INSERT INTO projects (id, created_at, updated_at, name, description)
VALUES (gen_random_uuid(), now(), now(), '{self.project}', 'Lab 4 fixture');
INSERT INTO members (id, created_at, updated_at, user_id, project_id, role_id)
SELECT gen_random_uuid(), now(), now(), account.id, p.id, r.id
FROM (VALUES {users}) AS account(id)
CROSS JOIN projects p CROSS JOIN roles r
WHERE p.name = '{self.project}' AND r.system_key = 'developer';
INSERT INTO models (id, created_at, updated_at, name, description, username, project, spec)
SELECT gen_random_uuid(), now(), now(), 'fixture-' || n, '', '{fixture_owner}',
       '{self.project}', '{json.dumps(MODEL_SPEC)}'::jsonb
FROM generate_series(1, {model_count}) AS n;
COMMIT;
""")
        models, members = self.sql(f"""
SELECT count(*) FROM models WHERE project = '{self.project}';
SELECT count(*) FROM members m JOIN projects p ON m.project_id = p.id
JOIN roles r ON r.id = m.role_id WHERE r.system_key = 'developer' AND p.name = '{self.project}';
""").splitlines()
        if int(models) != model_count or int(members) != expected_accounts:
            raise RuntimeError("Model or developer fixture count differs from the configuration")
        return registered

    def containers(self):
        ids = docker(*COMPOSE, "ps", "--status", "running", "-q", capture_output=True).stdout.split()
        ids.append(self.locust_name)
        records = docker_json("inspect", *ids)
        components = {}
        for container in records:
            name = container["Config"]["Labels"]["com.docker.compose.service"]
            host = container["HostConfig"]
            cpuset = host["CpusetCpus"]
            group = "generator" if name == "locust" else "monitor" if name in MONITORING else "target"
            components[name] = {
                "id": container["Id"], "image_id": container["Image"], "image": container["Config"]["Image"],
                "cpuset": cpuset, "cpu_group": group, "cpu_limit_cores": host["NanoCpus"] / 1e9,
                "memory_limit_bytes": host["Memory"],
            }
        expected = MONITORING | {"postgres", "nginx", "locust", "user-service", "model-service", "inference-service"}
        if set(components) != expected:
            raise RuntimeError(f"Missing running components: {', '.join(sorted(expected - set(components)))}")
        return components

    def reconcile(self, initial, prefix, warmup_end):
        total, warm = map(int, self.sql(f"""
SELECT count(*) FROM models WHERE project = '{self.project}';
SELECT count(*) FROM models WHERE project = '{self.project}' AND created_at <= to_timestamp({warmup_end});
""").splitlines())
        rows = {}
        for line in self.sql(
            f"SELECT name, id FROM models WHERE project = '{self.project}' AND name LIKE '{prefix}-%' ORDER BY name;"
        ).splitlines():
            name, uid = line.split("|")
            rows[name] = uid
        attempts = {
            record["model_name"]: record
            for record in read_jsonl(self.evidence / "requests.jsonl") if record["operation"] == "model_create"
        }
        acknowledged = {name: r["model_id"] for name, r in attempts.items() if r["outcome"] == "success"}
        mismatches = sorted(name for name, uid in acknowledged.items() if rows.get(name) != uid)
        invalid_written = sorted(name for name in rows.keys() & attempts.keys() if attempts[name]["intentional_invalid"])
        unexpected_writes = sorted(rows.keys() & attempts.keys() - acknowledged.keys() - set(invalid_written))
        result = {
            "reconciled_at": time.time(),
            "initial_models": initial, "post_warmup_models": warm, "final_models": total,
            "growth": total - initial, "acknowledged_model_creates": len(acknowledged),
            "acknowledged_row_mismatches": mismatches, "invalid_rows": invalid_written,
            "persisted_after_unexpected_result": unexpected_writes,
            "unmatched_persisted_rows": sorted(rows.keys() - attempts.keys()),
            "unattributed_growth": total - initial - len(rows),
        }
        write_json(self.evidence / "database.json", result)
        with (self.evidence / "persisted-models.csv").open("w") as data:
            data.write("model_name,model_id\n")
            for name, uid in rows.items():
                data.write(f"{name},{uid}\n")
        return result

    def stop(self):
        docker("stop", "-t", "2", self.locust_name, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, check=False)

    def teardown(self):
        self.stop()
        if self.project_seed_started:
            self.sql(f"""
BEGIN;
DELETE FROM models WHERE project = '{self.project}';
DELETE FROM projects WHERE name = '{self.project}';
COMMIT;
""")


def benchmark_run(profile, config, results, account_count, machine, generator_cpus):
    results.mkdir()
    suffix = secrets.token_hex(6)
    project = f"lab4-{suffix}-{profile}"
    config.update(profile=profile, project=project, prefix=f"lab4-{suffix}")
    write_json(results / "config.json", config)
    with tempfile.TemporaryDirectory(prefix="lab4-") as directory:
        account_file = Path(directory) / "accounts.json"
        account_file.touch(mode=0o600)
        stand = Stand(project, results, account_file, generator_cpus)
        try:
            print(f"{profile}: {results}", flush=True)
            print("Setup: starting the Locust container", flush=True)
            stand.setup()
            registered = stand.seed(config["initial_models"], account_count)
            components = stand.containers()
            write_json(results / "metadata.json", {
                "compose_project": PLATFORM, "generator_project": stand.project,
                "revision": TestPipeline.git("rev-parse", "HEAD").strip(),
                "image_ids": {name: container["image_id"] for name, container in components.items()},
                "host": machine,
                "containers": components, "gpu_used": False,
                "fixture_accounts": account_count, "fixture_accounts_registered": registered,
                "fixture_models": config["initial_models"],
            })
            try:
                print("Setup complete. Starting load test.", flush=True)
                stand.locust("workload.py")
            finally:
                if (results / "phases.json").exists():
                    schedule = json.loads((results / "phases.json").read_text())
                    database = stand.reconcile(config["initial_models"], config["prefix"], schedule.get("warmup_end", 0))
                    stand.locust("stand_client.py", "collect")
                    publish(results)
            if profile == "smoke":
                verify_smoke(results, database)
            return schedule
        finally:
            stand.teardown()


def verify_smoke(results, database):
    journeys = list(read_jsonl(results / "journeys.jsonl"))
    requests = list(read_jsonl(results / "requests.jsonl"))
    expected = (
        [("login", 200), ("project_token", 200), ("model_list", 200), ("model_create", 201)],
        [("model_list", 200), ("model_create", 422)],
    )
    for journey, expected_requests in zip(journeys, expected):
        actual = [(r["operation"], r["status"]) for r in requests if r["journey_id"] == journey["id"]]
        if actual != expected_requests:
            raise RuntimeError(f"Smoke API statuses differed from expected: {actual}")
    if (len(requests) != 6 or [j["outcome"] for j in journeys] != ["success", "expected_rejection"]
            or database["growth"] != 1 or database["acknowledged_model_creates"] != 1
            or any(database[key] for key in (
                "acknowledged_row_mismatches", "invalid_rows", "unmatched_persisted_rows",
                "persisted_after_unexpected_result", "unattributed_growth",
            ))):
        raise RuntimeError("Smoke model persistence or journey outcomes differed from expectations")
    print("Smoke verified HTTP 201 and 422 and exactly one persisted model.", flush=True)


def suite(args, stress_settings=None):
    info = docker_json("info", "--format", "{{json .}}")
    machine = {key: info[key] for key in ("NCPU", "MemTotal", "Architecture", "ServerVersion")}
    if args.generator_cpus and max(cpu_indices(args.generator_cpus)) >= machine["NCPU"]:
        raise ValueError("--generator-cpus exceeds Docker CPUs")
    running = docker(*COMPOSE, "ps", "--status", "running", "--services", capture_output=True).stdout.split()
    required = MONITORING | {"postgres", "nginx", "user-service", "model-service", "inference-service"}
    if missing := required - set(running):
        raise RuntimeError(f"Run make up before the benchmark. Missing services: {', '.join(sorted(missing))}")

    suite_id = f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    destination = args.output.resolve() / suite_id
    destination.mkdir(parents=True)
    print(f"Lab 4 evidence: {destination}", flush=True)
    config = vars(args).copy()
    for key in ("output", "smoke", "profile", "generator_cpus", "users", "spawn_rate"):
        del config[key]
    pacing = {"login_wait": LOGIN_WAIT_SECONDS, "request_wait": REQUEST_WAIT_SECONDS}
    selected = "smoke" if args.smoke else args.profile
    users = args.users or DEFAULT_STANDALONE_USERS
    write_json(destination / "inputs.json", {
        "compose_project": PLATFORM,
        "generator_cpus": args.generator_cpus,
        "source_revision": TestPipeline.git("rev-parse", "HEAD").strip(),
        "tracked_diff_sha256": hashlib.sha256(TestPipeline.git("diff", "--binary", "HEAD").encode()).hexdigest(),
        "benchmark_source_sha256": {
            name: hashlib.sha256((HERE / name).read_bytes()).hexdigest()
            for name in sorted((*LOCUST_FILES, "run.py", "report.py"))
        },
    })

    def run(profile, **settings):
        if profile == "stress":
            account_count = STRESS_PEAK_USERS
            profile_config = {
                "users": STRESS_BASE_USERS, "peak_users": STRESS_PEAK_USERS,
                "baseline_seconds": STRESS_BASE_SECONDS, "peak_seconds": STRESS_PEAK_SECONDS,
                "recovery_seconds": STRESS_RECOVERY_SECONDS,
                "initial_models": INITIAL_MODELS, "spawn_rate": DEFAULT_SPAWN_RATE, "invalid_per_block": 0,
                "min_operation": MIN_OPERATION_SAMPLES, "max_p95_ms": MAX_P95_MS, "max_errors": MAX_ERROR_RATE,
                "request_timeout": REQUEST_TIMEOUT_SECONDS, "reach_timeout": REACH_TIMEOUT_SECONDS,
                "rps_window": RPS_WINDOW_SECONDS, "seed": RANDOM_SEED,
            }
            if stress_settings:
                profile_config.update(stress_settings)
                account_count = profile_config["peak_users"]
        else:
            account_count = args.steps[-1] if profile == "ramp" else settings["users"]
            default_spawn_rate = RAMP_SPAWN_RATE if profile == "ramp" else DEFAULT_SPAWN_RATE
            profile_config = config | {"spawn_rate": args.spawn_rate or default_spawn_rate}
        return benchmark_run(
            profile, profile_config | pacing | settings, destination / profile, account_count, machine, args.generator_cpus,
        )

    try:
        if selected == "smoke":
            run("smoke", users=1, invalid_per_block=0)
        elif selected == "ramp":
            run("ramp", invalid_per_block=0)
        elif selected == "stress":
            run("stress")
        elif selected == "ramp-stress":
            run("ramp", invalid_per_block=0, compare_ramp_levels=True)
            run("stress")
        elif selected in ENDURANCE_MIX:
            run(selected, users=users, invalid_per_block=ENDURANCE_MIX[selected], baseline_from_ramp=False)
        else:
            ramp_run = run("ramp", invalid_per_block=0)
            ramp = ramp_run["capacity"]
            stable = ramp["last_stable"]
            baseline_users = stable["target_users"] if stable else args.steps[0]
            run("stress")
            endurance_users = args.users or baseline_users
            endurance_qualified = any(
                phase["target_users"] == endurance_users and phase.get("status") == "stable"
                for phase in ramp_run["phases"]
            )
            for profile, invalid_per_block in ENDURANCE_MIX.items():
                run(profile, users=endurance_users, invalid_per_block=invalid_per_block,
                    baseline_from_ramp=endurance_qualified)
    finally:
        if any(destination.glob("*/summary.json")):
            publish_suite(destination)
    print(f"Report: {destination / 'report.html'}", flush=True)


def positive_int(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return count


def cli(argv=None, *, stress_settings=None):
    parser = argparse.ArgumentParser(description=__doc__, argument_default=argparse.SUPPRESS)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--smoke", action="store_true", default=False, help="run one user through both creation paths")
    selection.add_argument("--profile", choices=("ramp", "stress", "ramp-stress", *ENDURANCE_MIX), default=None,
                           help="run only the selected profile (default: all five)")
    parser.add_argument("--output", type=Path, default=ROOT / "test-results" / "lab4")
    parser.add_argument("--generator-cpus", default=None, help="optional Docker CPU list or ranges for Locust")
    ramp_steps = list(range(RAMP_START_USERS, RAMP_MAX_USERS, RAMP_STEP_USERS)) + [RAMP_MAX_USERS]
    parser.add_argument("--steps", nargs="+", type=positive_int,
                        help=f"user counts for the ramp profile (default: {ramp_steps[0]} to "
                             f"{RAMP_MAX_USERS} in increments of up to {RAMP_STEP_USERS})")
    parser.add_argument("--users", type=positive_int, help="endurance user count")
    parser.add_argument("--spawn-rate", type=positive_int,
                        help=f"users started per second (default: {RAMP_SPAWN_RATE} for ramp, "
                             f"{DEFAULT_SPAWN_RATE} for endurance and smoke)")
    defaults = {"steps": ramp_steps, "users": None, "spawn_rate": None, "max_errors": MAX_ERROR_RATE}
    for name, default in {
        "initial-models": INITIAL_MODELS, "warmup": WARMUP_SECONDS, "ramp-interval": RAMP_INTERVAL_SECONDS,
        "min-operation": MIN_OPERATION_SAMPLES, "max-p95-ms": MAX_P95_MS,
        "endurance": 300, "comparison": 300, "smoke-seconds": 45, "rps-window": RPS_WINDOW_SECONDS,
        "request-timeout": REQUEST_TIMEOUT_SECONDS, "reach-timeout": REACH_TIMEOUT_SECONDS,
        "seed": RANDOM_SEED,
    }.items():
        defaults[name.replace("-", "_")] = default
        parser.add_argument(f"--{name}", type=positive_int, help=f"{name.replace('-', ' ')} (default {default})")
    parser.add_argument("--max-errors", type=float, help=f"unexpected error rate limit (default {MAX_ERROR_RATE})")
    args = parser.parse_args(argv)
    if args.profile == "stress" and (supplied := vars(args).keys() & defaults.keys()):
        options = ", ".join(f"--{name.replace('_', '-')}" for name in sorted(supplied))
        parser.error(f"Configure stress in stress-test/run.py. Unsupported stress options are {options}")
    for name, default in defaults.items():
        vars(args).setdefault(name, default)
    if args.steps != sorted(set(args.steps)):
        parser.error("--steps must be strictly increasing")
    if not args.smoke and args.profile in (None, "stress", "ramp-stress"):
        if not 0 < STRESS_BASE_USERS < STRESS_PEAK_USERS:
            parser.error("Stress requires 0 < STRESS_BASE_USERS < STRESS_PEAK_USERS")
        if min(STRESS_BASE_SECONDS, STRESS_PEAK_SECONDS, STRESS_RECOVERY_SECONDS) <= 0:
            parser.error("Stress durations must be positive")
    if not 0 < args.max_errors <= 1:
        parser.error("--max-errors must be in (0, 1]")
    signal.signal(signal.SIGTERM, interrupt)
    try:
        suite(args, stress_settings)
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(cli())
