"""Run named load phases with Locust and retain credential-free events."""
from datetime import datetime
import json
from pathlib import Path
import random
import time
from uuid import UUID, uuid4

import gevent
from locust import HttpUser, events, task
from locust.env import Environment
from requests.exceptions import Timeout

from measurement import stability, throughput, within


SPEC = {"provider_type": "HUGGING_FACE", "provider_hugging_face": {"repo": "ggml-org/tiny-llamas"}}
MODEL_LIST_LIMIT = 20
ROOT = Path("/results")


class Evidence:
    def __init__(self, config, requests_file, journeys_file):
        self.config = config
        self.requests_file = requests_file
        self.journeys_file = journeys_file
        self.phase = "startup"
        self.observed = []
        self.random = random.Random(config["seed"])
        self.invalid_slots = set()
        self.creates = 0
        self.journeys = 0

    def next_create_invalid(self):
        slot = self.creates % 10
        if slot == 0:
            self.invalid_slots = set(self.random.sample(range(10), self.config["invalid_per_block"]))
        self.creates += 1
        return slot in self.invalid_slots

    def request(self, response_time, start_time, context, **_kwargs):
        self.record_request(context["record"], start_time, response_time)

    def record_request(self, record, start, duration_ms):
        record.update(start=start, end=start + duration_ms / 1000, duration_ms=duration_ms)
        self.requests_file.write(json.dumps(record, separators=(",", ":")) + "\n")
        if record["phase"] == self.phase:
            self.observed.append(record)

    def journey(self, journey_id, phase, started, duration, outcome):
        record = {
            "id": journey_id, "phase": phase, "outcome": outcome,
            "start": started, "end": started + duration, "duration_ms": duration * 1000,
        }
        self.journeys_file.write(json.dumps(record, separators=(",", ":")) + "\n")
        self.journeys += 1


def token(body):
    if body is None or not isinstance(body.get("access_token"), str) or not body["access_token"].strip():
        return False
    try:
        expiry = datetime.fromisoformat(body.get("expires_at"))
    except (TypeError, ValueError):
        return False
    return expiry.tzinfo is not None and int(expiry.timestamp()) > time.time()


def valid_uuid(value):
    try:
        return UUID(value).int != 0
    except (ValueError, TypeError, AttributeError):
        return False


def valid_models_page(body, project):
    models = body.get("models")
    return isinstance(models, list) and len(models) <= MODEL_LIST_LIMIT and all(
        isinstance(model, dict) and model.get("project") == project and valid_uuid(model.get("id"))
        for model in models
    )


class Developer(HttpUser):
    def on_start(self):
        self.account = self.environment.accounts.pop()
        self.evidence = self.environment.evidence
        self.session = None
        self.project_grant = None
        self.first_request = True

    def on_stop(self):
        if hasattr(self, "account"):
            self.environment.accounts.append(self.account)

    def call(self, operation, method, path, status, *, check=None, invalid=False, model_name=None,
             journey_id, bearer=None, **options):
        wait_key = "login_wait" if self.first_request else "request_wait"
        self.first_request = False
        gevent.sleep(random.uniform(*self.evidence.config[wait_key]))
        record = {
            "operation": operation, "phase": self.evidence.phase, "journey_id": journey_id,
            "intentional_invalid": invalid, "model_name": model_name,
        }
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        started, clock = time.time(), time.monotonic()
        try:
            with self.client.request(
                method, path, name=operation, catch_response=True, headers=headers,
                context={"record": record}, timeout=self.evidence.config["request_timeout"],
                allow_redirects=False, **options,
            ) as response:
                actual = response.status_code
                data = {}
                failure = None
                if actual == 0:
                    failure = "timeout" if isinstance(response.error, Timeout) else "network"
                elif actual != status:
                    failure = "status"
                    if actual == 401 and bearer:
                        if operation in ("model_list", "model_create"):
                            self.project_grant = None
                        else:
                            self.session = None
                            self.project_grant = None
                elif check is not None:
                    try:
                        data = response.json()
                        if not isinstance(data, dict) or not check(data):
                            failure = "response"
                    except ValueError:
                        failure = "response"
                if failure:
                    response.failure(failure)
                else:
                    response.success()
                record.update(
                    status=actual, failure=failure, model_id=data.get("id") if model_name and not failure else None,
                    outcome="unexpected" if failure else "expected_rejection" if invalid else "success",
                )
                return None if failure else data
        finally:
            if "end" not in record:
                record.update(status=0, failure="interrupted", model_id=None, outcome="unexpected")
                self.evidence.record_request(record, started, (time.monotonic() - clock) * 1000)

    @task
    def developer_journey(self):
        if self.evidence.config["profile"] == "smoke" and self.evidence.journeys >= 2:
            return
        started = time.time()
        clock = time.monotonic()
        journey_id = uuid4().hex
        phase = self.evidence.phase
        outcome = "incomplete"
        config = self.evidence.config
        project = config["project"]
        models_path = f"/api/v1/projects/{project}/models"
        request = {"journey_id": journey_id}
        try:
            if not token(self.session):
                self.project_grant = None
                self.session = self.call(
                    "login", "POST", "/api/v1/auth/login", 200, check=token, json=self.account, **request,
                )
                if self.session is None:
                    return
            if not token(self.project_grant):
                self.project_grant = self.call(
                    "project_token", "POST", "/api/v1/auth/project-token", 200,
                    bearer=self.session["access_token"], check=token, json={"project_name": project}, **request,
                )
                if self.project_grant is None:
                    return
            bearer = self.project_grant["access_token"]
            models = self.call(
                "model_list", "GET", models_path, 200, bearer=bearer,
                check=lambda body: valid_models_page(body, project),
                params={"offset": 0, "limit": MODEL_LIST_LIMIT}, **request,
            )
            if models is None:
                return
            name = f'{config["prefix"]}-{journey_id}'
            invalid = self.evidence.next_create_invalid()
            payload = {"name": name}
            if not invalid:
                payload["spec"] = SPEC
            create = self.call(
                "model_create", "POST", models_path, 422 if invalid else 201,
                bearer=bearer, check=None if invalid else lambda body: (
                    body.get("name") == name and body.get("project") == project and valid_uuid(body.get("id"))
                ), json=payload, model_name=name, invalid=invalid, **request,
            )
            if create is not None:
                outcome = "expected_rejection" if invalid else "success"
        finally:
            self.evidence.journey(journey_id, phase, started, time.monotonic() - clock, outcome)


class Schedule:
    def __init__(self, config, evidence, runner):
        self.config = config
        self.evidence = evidence
        self.runner = runner
        self.phases = []
        self.result = {"phases": self.phases}

    def phase(self, name, users, kind, seconds=0, *, change=False):
        self.evidence.phase = name
        self.evidence.observed = []
        start = time.time()
        start_clock = time.monotonic()
        last_report, reported_requests = start_clock, 0
        print(f"{name}: start users={self.runner.user_count}/{users}", flush=True)

        def report_progress():
            nonlocal last_report, reported_requests
            now = time.monotonic()
            interval = now - last_report
            if interval < 5:
                return
            requests = self.evidence.observed[reported_requests:]
            errors = sum(request["outcome"] == "unexpected" for request in requests)
            print(f"{name}: live users={self.runner.user_count}/{users} "
                  f"rps={len(requests) / interval:.1f} unexpected={errors}/{len(requests)}", flush=True)
            last_report, reported_requests = now, len(self.evidence.observed)

        settled = True
        if change:
            spawn_rate = self.config["spawn_rate"]
            reach_timeout = self.config["reach_timeout"]
            if kind == "transition":
                user_change = users - self.runner.user_count
                # Remove excess users in one dispatch when returning to baseline.
                spawn_rate = max(spawn_rate, -user_change)
                reach_timeout += abs(user_change) / spawn_rate
            elif kind == "evaluation":
                reach_timeout = min(reach_timeout, seconds)
            self.runner.start(users, spawn_rate=spawn_rate)
            deadline = start_clock + reach_timeout
            while self.runner.user_count != users:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                report_progress()
                gevent.sleep(min(0.1, remaining))
            settled = self.runner.user_count == users
        deadline = start_clock + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if self.config["profile"] == "smoke" and self.evidence.journeys >= 2:
                break
            report_progress()
            gevent.sleep(min(0.2, remaining))
        end = time.time()
        observed = [r for r in self.evidence.observed if within(r, start, end)]
        counts = throughput(observed, [], end - start)
        summary = {
            "name": name, "kind": kind, "start": start, "end": end,
            "target_users": users, "actual_users": self.runner.user_count, "target_reached": settled,
        }
        if kind == "evaluation":
            summary.update(stability(
                observed, min_business=0, min_operation=self.config["min_operation"],
                max_p95_ms=self.config["max_p95_ms"], max_errors=self.config["max_errors"],
            ))
            if not settled or self.runner.user_count != users or end - start < seconds - 0.02:
                summary["status"] = "insufficient_observation"
            summary["successful_rps"] = counts["http_success"] / (end - start)
            summary["model_creates_per_second"] = counts["model_creates"] / (end - start)
        self.phases.append(summary)
        self.save()
        status = summary.get("status", kind)
        message = f"{name}: users={self.runner.user_count}/{users}; {status}"
        if kind == "evaluation":
            error_rate = summary["unexpected_error_rate"]
            rate = f"{error_rate:.2%}" if error_rate is not None else "n/a"
            message += f' unexpected={summary["unexpected_errors"]}/{summary["attempted_http"]} ({rate})'
            for operation, p95 in summary["p95_ms"].items():
                latency = f"{p95:.1f}ms" if p95 is not None else "n/a"
                message += f' {operation}_p95={latency} (n={summary["success_samples"][operation]})'
            if status == "degraded":
                message += f' breaches={", ".join(summary["breaches"])}'
        print(message, flush=True)
        return summary

    def save(self):
        temporary = ROOT / ".phases.tmp"
        temporary.write_text(json.dumps(self.result, indent=2) + "\n")
        temporary.replace(ROOT / "phases.json")

    def move(self, name, users):
        result = self.phase(name, users, "transition", change=True)
        if not result["target_reached"]:
            raise RuntimeError(f"target user count was not reached during {name}")

    def warmup(self, users):
        self.move("initial-ramp", users)
        warmup = self.phase("warmup", users, "warmup", self.config["warmup"])
        self.result["warmup_end"] = warmup["end"]
        self.save()

    def ramp(self):
        self.result["warmup_end"] = time.time()
        interval = self.config["ramp_interval"]
        compare_levels = self.config.get("compare_ramp_levels", False)
        last_stable = first_breach = None
        for users in self.config["steps"]:
            if compare_levels:
                self.move(f"ramp-to-{users}", users)
            plateau = self.phase(f"ramp-{users}", users, "evaluation", interval, change=not compare_levels)
            if plateau["status"] == "stable":
                last_stable = plateau
            elif plateau["status"] == "degraded":
                first_breach = first_breach or plateau
                if not compare_levels:
                    break
        self.result["capacity"] = {
            "last_stable": last_stable, "first_breach": first_breach, "tested_through": users,
            "status": "observed_breach" if first_breach else "tested_bound" if last_stable else "insufficient_observation",
        }

    def stress(self):
        baseline_users = self.config["users"]
        peak_users = self.config["peak_users"]
        self.move("ramp-to-baseline", baseline_users)
        self.result["warmup_end"] = time.time()
        baseline = self.phase("baseline", baseline_users, "evaluation", self.config["baseline_seconds"])
        self.move("ramp-to-peak", peak_users)
        peak = self.phase("peak", peak_users, "evaluation", self.config["peak_seconds"])
        self.result["stress"] = {"baseline": baseline, "peak": peak}
        self.save()
        self.move("return-to-baseline", baseline_users)
        self.result["stress"]["recovery"] = self.phase(
            "recovery", baseline_users, "evaluation", self.config["recovery_seconds"],
        )

    def fixed(self):
        users = self.config["users"]
        if self.config["profile"] == "smoke":
            # Start the user within the measured phase so both journeys are attributable.
            self.result["warmup_end"] = time.time()
            self.phase("journeys", users, "smoke", self.config["smoke_seconds"], change=True)
        else:
            self.warmup(users)
            duration = self.config["endurance"]
            comparison = min(self.config["comparison"], duration / 2)
            self.phase("beginning", users, "evaluation", comparison)
            if duration > 2 * comparison:
                self.phase("middle", users, "evaluation", duration - 2 * comparison)
            self.phase("end", users, "evaluation", comparison)

    def run(self):
        profile = self.config["profile"]
        if profile == "ramp":
            self.ramp()
        elif profile == "stress":
            self.stress()
        else:
            self.fixed()
        self.evidence.phase = "drain"
        started = time.time()
        self.runner.stop()
        self.phases.append({
            "name": "drain", "kind": "drain", "start": started, "end": time.time(),
            "target_users": 0, "actual_users": self.runner.user_count, "target_reached": self.runner.user_count == 0,
        })
        self.save()


def run():
    config = json.loads((ROOT / "config.json").read_text())
    accounts = json.loads(Path("/run/lab4/accounts.json").read_text())
    with (ROOT / "requests.jsonl").open("w", buffering=1) as requests_file, (ROOT / "journeys.jsonl").open("w", buffering=1) as journeys_file:
        evidence = Evidence(config, requests_file, journeys_file)
        if config["profile"] == "smoke":
            # The first journey is valid, the second is intentionally invalid.
            evidence.next_create_invalid = lambda: evidence.journeys == 1
        environment = Environment(
            user_classes=[Developer], events=events, host="http://nginx", stop_timeout=config["request_timeout"] * 4 + 5,
        )
        environment.accounts = accounts
        environment.evidence = evidence
        environment.events.request.add_listener(evidence.request)
        runner = environment.create_local_runner()
        try:
            Schedule(config, evidence, runner).run()
        finally:
            runner.quit()


if __name__ == "__main__":
    run()
