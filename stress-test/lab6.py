"""Compare tracing and logging under the Lab 4 load scenarios."""
import argparse
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import secrets
import signal
import subprocess

from lab6_report import publish
from run import COMPOSE, ROOT, cli as lab4, docker, interrupt, positive_int, write_json


SERVICES = ("user-service", "model-service", "inference-service")
MODES = {
    "baseline": ("0", "info"),
    "tracing": ("1", "info"),
    "logging": ("0", "debug"),
    "both": ("1", "debug"),
}
SHORT_STRESS = {
    "users": 100, "peak_users": 1000, "baseline_seconds": 22, "peak_seconds": 22,
    "recovery_seconds": 22,
}


def mode_override(path):
    variables = (
        '      OTEL_ENABLED: "${LAB6_TRACING:?required by Lab 6}"\n'
        '      LOG_LEVEL: "${LAB6_LOG_LEVEL:?required by Lab 6}"\n'
    )
    path.write_text("services:\n" + "".join(f"  {name}:\n    environment:\n{variables}" for name in SERVICES))


def activate(override, tracing, level):
    docker(*COMPOSE, "-f", str(override), "up", "-d", "--no-deps", "--no-build",
           *SERVICES, env=dict(os.environ, LAB6_TRACING=tracing, LAB6_LOG_LEVEL=level))
    # Refresh the backend IPs used by nginx after Compose recreates the services.
    docker(*COMPOSE, "exec", "-T", "nginx", "nginx", "-s", "reload")
    docker(*COMPOSE, "exec", "-T", "nginx", "sh", "-ec",
           'for i in $(seq 1 60); do '
           'wget -qO /dev/null http://nginx/ready && exit 0; '
           'sleep 1; done; exit 1')


def run(args, destination, selected_modes=MODES):
    write_json(destination / "matrix.json", {
        "short": args.short, "modes": {name: {"tracing": bool(int(tracing)), "log_level": level}
                                       for name, (tracing, level) in MODES.items()},
        **({"profiles": ["ramp", "stress"]} if args.short else {}),
    })
    override = destination / "compose.override.yaml"
    mode_override(override)
    options = ["--users", str(args.users or 100)]
    stress_settings = SHORT_STRESS if args.short else None
    if args.short:
        options += ["--profile", "ramp-stress", "--steps", "100", "300", "600", "--ramp-interval", "22",
                    "--spawn-rate", "20"]
    try:
        for name in selected_modes:
            tracing, level = MODES[name]
            print(f"Lab 6: {name} (OTEL_ENABLED={tracing}, LOG_LEVEL={level})", flush=True)
            activate(override, tracing, level)
            result = lab4(["--output", str(destination / name), *options], stress_settings=stress_settings)
            if result:
                raise SystemExit(result)
    finally:
        try:
            publish(destination)
            print(f"Lab 6 report: {destination / 'report.html'}", flush=True)
        finally:
            docker(*COMPOSE, "up", "-d", "--no-deps", "--no-build", *SERVICES)
            docker(*COMPOSE, "exec", "-T", "nginx", "nginx", "-s", "reload")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--short", action="store_true", help="run only the ramp and stress scenarios")
    parser.add_argument("--users", type=positive_int, help="fixed endurance load across all four modes")
    parser.add_argument("--output", type=Path, default=ROOT / "test-results" / "lab6")
    args = parser.parse_args()
    # Four modes share the main Compose stack and must be run sequentially.
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    destination = output / f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    locks = ROOT / "stress-test" / ".lab4-accounts"
    locks.mkdir(mode=0o700, exist_ok=True)
    with (locks / "lab6.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another Lab 6 run is using the Compose stack")
        destination.mkdir()
        print(f"Lab 6 evidence: {destination}", flush=True)
        signal.signal(signal.SIGTERM, interrupt)
        run(args, destination)


if __name__ == "__main__":
    main()
