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
sys.path.insert(0, str(SCRIPT_DIR.parent))
from run_test_pipeline import TestPipeline, interrupt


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
            environment.write(f"image={image}\ncpuset={cpu}\n")
            environment.flush()
            run("docker", "version", "--format",
                "docker_server={{.Server.Version}} platform={{.Server.Os}}/{{.Server.Arch}}", stdout=environment)
            run("go", "version", "-m", str(binary), stdout=environment)

    measurements = results / "benchmark.json"
    pipeline = TestPipeline("integration", project=f"inference-tests-bench-{os.getpid()}",
                            results=results / "stand", history=results / "history")
    pipeline.env["TEST_DEPLOYMENT_MANAGER_SYNC_INTERVAL"] = "1h"
    pipeline.initialize()
    try:
        pipeline.prepare()
        pipeline.compose("build", "inference-service")
        pipeline.compose("up", "-d", "--no-deps", "--no-build", "inference-service")
        pipeline.compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "curl", "runner",
                         "-fsS", "--retry", "30", "--retry-connrefused", "--retry-delay", "1",
                         "--max-time", "2", "-o", "/dev/null", "http://inference-service:9092/v1/deployments")
        pipeline.compose("exec", "-T", "postgres", "psql", "-U", "test", "-d", "inference_test",
                         "-v", "ON_ERROR_STOP=1", "-v", "seed_project=transport-benchmark",
                         "-v", "seed_count=20", "-v", "seed_status=RUNNING", "-f", "-",
                         input=(ROOT / "infra" / "postgres" / "seed_deployments.sql").read_text())
        with measurements.open("wb") as output:
            pipeline.docker("run", "--rm", "--name", pipeline.runner, "--cpuset-cpus", cpu,
                            "--network", pipeline.network, "--read-only", "--cap-drop", "ALL",
                            "--security-opt", "no-new-privileges",
                            image, "-warmup", str(warmup), "-samples", str(samples), stdout=output)
    except subprocess.CalledProcessError:
        for name in ("setup.log", "ready.log"):
            path = pipeline.results / name
            if path.is_file():
                print(f"{name}:\n{path.read_text()[-4000:]}", file=sys.stderr)
        raise
    finally:
        errors = pipeline.cleanup()
        if pipeline.exists("image", pipeline.runner_image):
            pipeline.docker("image", "rm", pipeline.runner_image, check=False)
        if errors:
            print((pipeline.results / "cleanup.log").read_text(), file=sys.stderr)
    if errors:
        raise RuntimeError("could not restore and clean the benchmark stand")
    run("uv", "run", "--script", str(SCRIPT_DIR / "report.py"), str(measurements))


def main():
    parser = argparse.ArgumentParser(description="Run the deployment transport benchmark in Docker")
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
