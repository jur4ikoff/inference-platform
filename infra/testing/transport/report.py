# /// script
# requires-python = ">=3.10"
# dependencies = ["matplotlib==3.10.8"]
# ///

import argparse
import io
import json
import statistics
from html import escape
from pathlib import Path

from matplotlib.figure import Figure
from matplotlib.ticker import PercentFormatter


PERCENTILES = (50, 75, 90, 95, 99)


def load_report(path):
    report = json.loads(path.read_text(encoding="utf-8"))
    if "scenarios" not in report:
        report["scenarios"] = [{
            "name": "Read deployment by ID",
            "elapsed_ns": report["elapsed_ns"],
            "transports": report["transports"],
        }]
    if not report["scenarios"]:
        raise ValueError("expected at least one benchmark scenario")
    for scenario in report["scenarios"]:
        transports = scenario["transports"]
        if len(transports) != 2 or len({transport["name"] for transport in transports}) != 2:
            raise ValueError("expected exactly two distinct transports per scenario")
        for transport in transports:
            samples = transport["samples"]
            if len(samples) < 100 or len(samples) != transport["measurement"]["operations"]:
                raise ValueError(f"invalid sample count for {scenario['name']} / {transport['name']}")
    return report


def latency_us(transport):
    return [sample["latency_ns"] / 1_000 for sample in transport["samples"]]


def plots(transports):
    figure = Figure(figsize=(10, 10), layout="constrained")
    timeline, histogram, distribution = figure.subplots(3, 1)
    all_values = [value for transport in transports for value in latency_us(transport)]
    low, high = min(all_values), max(all_values)
    if high == low:
        high = low + 1
    log_bins = low > 0 and high >= 10 * low
    if log_bins:
        histogram.set_xscale("log")
        edges = [low * (high / low) ** (i / 35) for i in range(35)] + [high]
    else:
        edges = [low + (high - low) * i / 35 for i in range(35)] + [high]

    for transport in transports:
        name = transport["name"]
        values = latency_us(transport)
        times = [sample["elapsed_ns"] / 1_000_000 for sample in transport["samples"]]
        timeline.plot(times, values, label=name, linewidth=0.8, alpha=0.8)
        histogram.hist(values, bins=edges, histtype="step", label=name, linewidth=1.5)
        distribution.ecdf(values, label=name, linewidth=1.5)

    timeline.set(title="Latency over elapsed time", xlabel="Elapsed time (ms)", ylabel="Latency (µs)")
    histogram.set(title="Latency histogram", xlabel="Latency (µs)", ylabel="Requests")
    distribution.set(title="Empirical latency distribution", xlabel="Latency (µs)", ylabel="Requests at or below")
    distribution.yaxis.set_major_formatter(PercentFormatter(1))
    if log_bins:
        distribution.set_xscale("log")
    for axis in (timeline, histogram, distribution):
        axis.grid(alpha=0.22)
        axis.legend()

    output = io.StringIO()
    figure.savefig(output, format="svg")
    svg = output.getvalue()
    return svg[svg.index("<svg"):]


def render_scenario(scenario):
    rows = []
    for transport in scenario["transports"]:
        percentiles = statistics.quantiles(latency_us(transport), n=100, method="inclusive")
        counts = [transport[phase]["operations"] for phase in ("warmup", "measurement", "teardown")]
        cells = "".join(f"<td>{count}</td>" for count in (*counts, sum(counts)))
        cells += "".join(f"<td>{percentiles[p - 1]:.2f}</td>" for p in PERCENTILES)
        rows.append(f"<tr><th scope='row'>{escape(transport['name'])}</th>{cells}</tr>")

    headers = "".join(f"<th scope='col'>p{p} (µs)</th>" for p in PERCENTILES)
    elapsed = scenario["elapsed_ns"] / 1_000_000
    return f"""<section>
<h2>{escape(scenario['name'])}</h2>
<p>Scenario duration {elapsed:.2f} ms</p>
<div class="table"><table>
<thead><tr><th scope="col">Transport</th><th scope="col">Warmup</th><th scope="col">Measured</th>
<th scope="col">Teardown</th><th scope="col">Total requests</th>{headers}</tr></thead>
<tbody>{''.join(rows)}</tbody>
</table></div>
<figure aria-label="Latency time series, histogram, and empirical distribution">
{plots(scenario['transports'])}</figure>
</section>
"""


def render(report, raw_name):
    elapsed = report["elapsed_ns"] / 1_000_000
    overhead = report["overhead"]
    if report.get("stand") == "mock":
        topology = ("gRPC and HTTP use loopback TCP connections to a mock server in the same container. "
                    "Both serve the same in-memory deployment fixtures and serialize each response on demand.")
    elif report.get("stand") == "inference-service":
        topology = ("Direct HTTP and gRPC to the same inference-service, using the same read operations "
                    "and PostgreSQL fixtures.")
    elif report.get("stand") == "compose":
        topology = ("Public HTTP through NGINX and model-service versus direct gRPC to inference-service. "
                    "Both paths use the real PostgreSQL database. The write scenario includes Docker container startup.")
    else:
        topology = "gRPC and HTTP over warm loopback TCP connections using an in-memory benchmark fixture."
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deployment transport benchmark</title>
<style>
body {{ font: 16px system-ui, sans-serif; max-width: 1000px; margin: 2rem auto; padding: 0 1rem; }}
table {{ border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }}
th, td {{ border-bottom: 1px solid #ccc; padding: .5rem; text-align: right; }}
th:first-child {{ text-align: left; }}
.table {{ overflow-x: auto; }}
svg {{ display: block; width: 100%; height: auto; }}
</style>
<main>
<h1>Deployment transport benchmark</h1>
<p>{topology}
Latency includes the client call, network exchange, response serialization and decoding.</p>
<p>Run time {elapsed:.2f} ms · {escape(report['go_version'])} · {escape(report['platform'])} ·
GOMAXPROCS={report['gomaxprocs']} · {escape(report['started_at'])}</p>
<p>Request totals include warmup and measured workload calls. Fixture preparation, validation calls,
and stand cleanup are outside the latency samples. Percentiles and plots use the measured phase.
Percentiles use linear interpolation.</p>
<p>Harness baseline over {overhead['operations']:,} no-op measurements:
{overhead['wall_ns_per_op']:.2f} ns/op including clocks and sample storage,
{overhead['observed_ns_per_op']:.2f} ns/op within the timed window.
Latency values are reported as observed.</p>
<p><a href="{escape(raw_name, quote=True)}">Raw measurements (JSON)</a></p>
<section aria-labelledby="chart-guide">
<h2 id="chart-guide">How to read the charts</h2>
<dl>
<dt><strong>Latency over elapsed time</strong></dt>
<dd>The horizontal axis shows when each measured request completed, in milliseconds since
the scenario began. The vertical axis shows how long that request took, in microseconds.
Use this chart to spot latency spikes and changes during the run.</dd>
<dt><strong>Latency histogram</strong></dt>
<dd>The horizontal axis groups latency into ranges. The vertical axis counts the measured
requests in each range. Taller bins show where more requests fell. Use the same bin to
compare the two transports.</dd>
<dt><strong>Empirical latency distribution</strong></dt>
<dd>For each latency on the horizontal axis, the curve shows the percentage of measured
requests that completed within that time. A curve that reaches 95% at 50 µs means that
95% of requests took 50 µs or less.</dd>
</dl>
</section>
{''.join(render_scenario(scenario) for scenario in report['scenarios'])}
</main>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="Render a deployment read benchmark report")
    parser.add_argument("samples", type=Path)
    args = parser.parse_args()
    report = render(load_report(args.samples), args.samples.name)
    args.samples.with_name("report.html").write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
