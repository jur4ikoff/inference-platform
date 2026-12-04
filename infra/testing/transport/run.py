import argparse
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parents[2]
MODULE = ROOT / "internal-api"


def run(*command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def benchmark(cpu, warmup, samples):
    destination = ROOT / "test-results" / "transport"
    destination.mkdir(parents=True, exist_ok=True)
    print(f"Benchmark results: {destination}", flush=True)
    with (destination.parent / ".transport.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix=".transport-", dir=destination.parent) as directory:
            staging = Path(directory)
            collect_results(staging, cpu, warmup, samples)
            for name in ("image.id", "environment.txt", "benchmark.json", "report.html"):
                (staging / name).replace(destination / name)
    print(f"Report: {destination / 'report.html'}")


def collect_results(results, cpu, warmup, samples):
    arch = run("docker", "version", "--format", "{{.Server.Arch}}", capture_output=True, text=True).stdout.strip()
    version = next(line.split()[1] for line in (MODULE / "go.mod").read_text().splitlines() if line.startswith("go "))
    image_file = results / "image.id"
    with tempfile.TemporaryDirectory(prefix="transport-benchmark-") as directory:
        context = Path(directory)
        binary = context / "transport-benchmark"
        build_env = dict(os.environ, GOOS="linux", GOARCH=arch, CGO_ENABLED="0", GOTOOLCHAIN=f"go{version}")
        run("go", "-C", str(MODULE), "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
            "-o", str(binary), "./cmd/transport-benchmark", env=build_env)
        shutil.copyfile(SCRIPT_DIR / "Dockerfile", context / "Dockerfile")
        run("docker", "build", "--network", "none", "--platform", f"linux/{arch}",
            "--label", f"org.inference-platform.benchmark.run={results.name}",
            "--iidfile", str(image_file), directory)
        image = image_file.read_text().strip()
        with (results / "environment.txt").open("w", encoding="utf-8") as environment:
            environment.write(f"image={image}\ncpuset={cpu}\nstand=mock\nnetwork=loopback\n")
            environment.flush()
            run("docker", "version", "--format",
                "docker_server={{.Server.Version}} platform={{.Server.Os}}/{{.Server.Arch}}", stdout=environment)
            run("go", "version", "-m", str(binary), stdout=environment)

    measurements = results / "benchmark.json"
    container_id = results / "container.id"
    try:
        with measurements.open("wb") as output:
            run("docker", "run", "--rm", "--cidfile", str(container_id), "--cpuset-cpus", cpu,
                "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                image, "-warmup", str(warmup), "-samples", str(samples), stdout=output)
    except (KeyboardInterrupt, SystemExit):
        if container_id.is_file():
            identifier = container_id.read_text().strip()
            if identifier:
                subprocess.run(("docker", "stop", "--time", "2", identifier), check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        raise
    run("uv", "run", "--script", str(SCRIPT_DIR / "report.py"), str(measurements))


def interrupt(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description="Benchmark gRPC and HTTP against a mock deployment server in Docker")
    parser.add_argument("--cpu", default=os.environ.get("BENCH_CPU") or "0")
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]+", args.cpu):
        parser.error("--cpu must be one logical CPU index")
    if args.warmup < 1 or args.samples < 100:
        parser.error("use at least one warmup request and 100 measured requests")
    signal.signal(signal.SIGTERM, interrupt)
    try:
        benchmark(args.cpu, args.warmup, args.samples)
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
