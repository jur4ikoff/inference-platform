"""Render Lab 4 JSON, CSV and standalone HTML evidence."""
import argparse
from collections import defaultdict
import csv
from html import escape
import json
import math
from pathlib import Path

from measurement import BUSINESS, PERCENTILES, percentile, read_jsonl, throughput, within


RECORDED_BUSINESS = BUSINESS | {"project_read"}
UNITS = {
    "cpu_cores": "cores", "working_set_bytes": "bytes",
    "block_read_bytes_per_second": "bytes/s", "block_write_bytes_per_second": "bytes/s",
}


def load(path):
    return json.loads(path.read_text())


def export(path, columns, rows):
    with path.open("w", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def distribution(values):
    return {"samples": len(values)} | {f"p{p}": percentile(values, p) for p in PERCENTILES}


def latency_rows(groups):
    summaries, histograms, cumulative = [], [], []
    for (phase, operation, outcome), values in sorted(groups.items()):
        group = {"phase": phase, "operation": operation, "outcome": outcome}
        summaries.append(group | distribution(values))
        # Fixed powers of two in ms make histograms comparable across profiles.
        bins = defaultdict(int)
        counts = defaultdict(int)
        for value in values:
            bins[0 if value <= 1 else 2 ** math.ceil(math.log2(value))] += 1
            counts[value] += 1
        histograms.extend(group | {"upper_ms": max(1, upper), "count": count} for upper, count in sorted(bins.items()))
        count_at_or_below = 0
        for value, count in sorted(counts.items()):
            count_at_or_below += count
            cumulative.append(group | {
                "duration_ms": value, "request_count": count_at_or_below, "fraction": count_at_or_below / len(values),
            })
    return summaries, histograms, cumulative


def measurement_windows(phases, requests, journeys, seconds):
    rows = []
    for phase in phases:
        phase_name, start, end = (phase[key] for key in ("name", "start", "end"))
        if end <= start:
            continue
        windows = math.ceil((end - start) / seconds)
        by_window = [([], []) for _ in range(windows)]
        for idx, events in enumerate((requests, journeys)):
            for event in events:
                if event["phase"] == phase_name and within(event, start, end):
                    window = min(int((event["end"] - start) // seconds), windows - 1)
                    by_window[window][idx].append(event)
        for index, (http, journey) in enumerate(by_window):
            left = start + index * seconds
            right = min(end, left + seconds)
            totals = throughput(http, journey, right - left)
            rates = {f"{key}_per_second": value / totals["seconds"] for key, value in totals.items() if key != "seconds"}
            rows.append({"phase": phase_name, "start": left, "end": right, "partial": right - left < seconds}
                        | totals | rates)
    return rows


def resources(phases, metadata, source):
    rows, summary = [], {}
    for phase in phases:
        start, end = phase["start"], phase["end"]
        components = {}
        for component, container in sorted(metadata["containers"].items()):
            metrics = {}
            for metric, unit in UNITS.items():
                entry = source.get(metric, {"series": [], "error": "Prometheus evidence unavailable"})
                samples = [
                    [float(t), float(v)] for series in entry["series"]
                    if series["metric"].get("container_id") == container["id"] for t, v in series["values"]
                    if start <= float(t) < end and math.isfinite(float(v))
                ]
                samples.sort()
                if metric != "working_set_bytes":
                    samples = [(t, (v - v_prev) / (t - t_prev))
                               for (t_prev, v_prev), (t, v) in zip(samples, samples[1:])
                               if t > t_prev and v >= v_prev and t - t_prev <= 15]
                values = [value for _, value in samples]
                metrics[metric] = {
                    "min": min(values) if values else None, "max": max(values) if values else None,
                    "mean": sum(values) / len(values) if values else None,
                    "unit": unit, "samples": len(values),
                    "missing": not values, "query_error": entry["error"],
                }
                rows.extend({
                    "phase": phase["name"], "component": component, "metric": metric,
                    "time": timestamp, "value": value, "unit": unit,
                } for timestamp, value in samples)
            components[component] = metrics
        summary[phase["name"]] = components
    return rows, summary


def summarize_phases(phases, requests, journeys, windows):
    summary = {}
    for phase in phases:
        start, end, name = (phase[key] for key in ("start", "end", "name"))
        if end <= start:
            continue
        began = [r for r in requests if r["phase"] == name]
        included = [r for r in began if within(r, start, end)]
        began_journeys = [j for j in journeys if j["phase"] == name]
        finished = [j for j in began_journeys if within(j, start, end)]
        business = sum(r["operation"] in RECORDED_BUSINESS for r in included)
        intentional = sum(r["intentional_invalid"] for r in included)
        total = throughput(included, finished, end - start)
        rates = {f"{key}_per_second": value / total["seconds"] for key, value in total.items() if key != "seconds"}
        complete = [window for window in windows if window["phase"] == name and not window["partial"]]
        summary[name] = total | rates | {
            "business_attempts": business, "intentional_invalid_attempts": intentional,
            "achieved_invalid_fraction": intentional / business if business else None,
            "unexpected_error_rate": total["unexpected_errors"] / len(included) if included else None,
            "expected_rejection_rate": total["expected_rejections"] / len(included) if included else None,
            "journey_incomplete_rate": total["incomplete_journeys"] / len(finished) if finished else None,
            "unexpected_timeouts": sum(r["failure"] == "timeout" for r in included),
            "http_5xx": sum(r["status"] >= 500 for r in included),
            "requests_crossing_phase": len(began) - len(included),
            "journeys_crossing_phase": len(began_journeys) - len(finished),
            "partial_windows": sum(w["phase"] == name and w["partial"] for w in windows),
            "complete_windows": len(complete),
            "low_window_sample": len(complete) < 10,
            "rps_percentiles": {
                key: {f"p{p}": percentile([row[key] for row in complete], p) for p in (50, 95, 99)}
                for key in ("http_attempts_per_second", "http_success_per_second", "model_creates_per_second")
            },
        }
    return summary


def mix(requests, journeys):
    business = sum(r["operation"] in RECORDED_BUSINESS for r in requests)
    intentional = sum(r["intentional_invalid"] for r in requests)
    return {
        "attempted_business": business,
        "intentional_invalid_attempts": intentional,
        "achieved_invalid_fraction": intentional / business if business else None,
        "expected_rejections": sum(r["outcome"] == "expected_rejection" for r in requests),
        "unexpected_errors": sum(r["outcome"] == "unexpected" for r in requests),
        "incomplete_journeys": sum(j["outcome"] == "incomplete" for j in journeys),
    }


STYLE = """body{font:15px system-ui;max-width:1250px;margin:2rem auto;padding:0 1rem;color:#17233a}
table{border-collapse:collapse;display:block;overflow:auto}td,th{padding:.35rem .7rem;border:1px solid #d5dbe5;text-align:left}
pre{white-space:pre-wrap;overflow-wrap:anywhere}canvas{width:100%;height:auto;border:1px solid #d5dbe5}
section{margin-block:2rem} select{font:inherit;margin-inline:.4rem} a{color:#1454a4}
iframe{display:block;width:100%;height:34rem;border:1px solid #d5dbe5}
#measurements:target{margin-top:0}"""


def html(title, body):
    return f'<!doctype html><meta charset="utf-8"><title>{escape(title)}</title><style>{STYLE}</style><h1>{escape(title)}</h1>{body}'


def table(rows, columns):
    def cell(value):
        if value is None:
            return "—"
        if isinstance(value, float):
            return escape(f"{value:.5g}")
        return escape(str(value))
    head = "".join(f"<th>{escape(key)}</th>" for key in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell(row.get(key))}</td>" for key in columns) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


CHART = """
<script>
const evidence = JSON.parse(document.getElementById('evidence').textContent);
const mode = document.getElementById('mode'), series = document.getElementById('series');
const canvas = document.getElementById('chart'), ctx = canvas.getContext('2d');
const caption = document.getElementById('caption');
const color = '#18539e', bounds = [80, 20, 1080, 330];
function draw(){
 const [l,t,r,b] = bounds, kind = mode.value, key = series.value;
 const points = evidence[kind][key] || [];
 ctx.clearRect(0,0,canvas.width,canvas.height);
 if(!points.length){caption.textContent='No samples';return;}
 const time = ['Latency over time','Requests per second','Resources over time'].includes(kind);
 const bars = kind === 'Latency histogram';
 const ymin = 0;
 const ymax = Math.max(...points.map(p=>p[1]), 1);
 const first = time ? evidence.phases[0][1] : bars ? 0 : points[0][0];
 const last = time ? evidence.phases.at(-1)[2] : points.at(-1)[0];
 const x = n => l+(n-first)/Math.max(1e-9,last-first)*(r-l);
 const y = n => b-(n-ymin)/(ymax-ymin)*(b-t);
 ctx.font='12px system-ui';
 for(let i=0;i<=5;i++){
   const val=ymax*i/5;
   ctx.strokeStyle='#d5dbe5';ctx.beginPath();ctx.moveTo(l,y(val));ctx.lineTo(r,y(val));ctx.stroke();
   ctx.fillStyle='#17233a';ctx.fillText(val.toPrecision(3),8,y(val)+4);
   const v=first+(last-first)*i/5;
   ctx.fillText((time ? v-first : v).toPrecision(4), x(v)-10,b+20);
 }
 if(time)for(const [name,start,end] of evidence.phases){
   const left=x(start);ctx.strokeStyle='#9eaabb';ctx.beginPath();ctx.moveTo(left,t);ctx.lineTo(left,b);ctx.stroke();
   if(x(end)-left>65){ctx.fillStyle='#17233a';ctx.fillText(name,left+2,t+12,x(end)-left-3);}
 }
 ctx.fillStyle=color;ctx.strokeStyle=color;
 if(bars){for(const [px,py] of points){ctx.fillRect(x(px)-3,y(py),6,b-y(py));}}
 else if(kind==='Latency over time'){for(const [px,py] of points){ctx.fillRect(x(px),y(py),2,2);}}
 else {
   ctx.beginPath();
   points.forEach(([px,py],i)=>{
     if(i===0 || kind==='Resources over time' && px-points[i-1][0]>15)ctx.moveTo(x(px),y(py));
     else ctx.lineTo(x(px),y(py));
     ctx.fillRect(x(px)-1,y(py)-1,3,3);
   });
   ctx.stroke();
 }
 caption.textContent=points.length+' plotted samples · '+(time?'seconds from run start':'duration in milliseconds');
}
function choices(){
 const keys=Object.keys(evidence[mode.value]);
 series.replaceChildren(...keys.map(k=>new Option(k,k)));
 draw();
}
for(const key of Object.keys(evidence).filter(k=>k!=='phases')) mode.add(new Option(key,key));
mode.onchange=choices;series.onchange=draw;choices();
</script>"""


def charts(phases, requests, journeys, histograms, cumulative, windows, resources):
    groups = {name: defaultdict(list) for name in (
        "Latency over time", "Latency histogram", "Latency cumulative distribution",
        "Requests per second", "Resources over time",
    )}
    groups["phases"] = [[p["name"], p["start"], p["end"]] for p in phases]
    for event in requests:
        groups["Latency over time"][f'{event["operation"]} / {event["outcome"]}'].append(
            [event["end"], event["duration_ms"]])
    for event in journeys:
        groups["Latency over time"][f'journey / {event["outcome"]}'].append([event["end"], event["duration_ms"]])
    for name, rows, x, y in (
        ("Latency histogram", histograms, "upper_ms", "count"),
        ("Latency cumulative distribution", cumulative, "duration_ms", "fraction"),
    ):
        for row in rows:
            groups[name][f'{row["phase"]} / {row["operation"]} / {row["outcome"]}'].append([row[x], row[y]])
    for window in windows:
        for key, value in window.items():
            if key.endswith("_per_second"):
                groups["Requests per second"][key].append([window["end"], value])
    for row in resources:
        groups["Resources over time"][f'{row["component"]} / {row["metric"]}'].append([row["time"], row["value"]])
    for name in ("Latency over time", "Resources over time"):
        for values in groups[name].values():
            values.sort()
    # Full resolution evidence is available in CSV and JSONL.
    for values in groups.values():
        if isinstance(values, dict):
            for name, points in values.items():
                if len(points) > 4000:
                    values[name] = points[::math.ceil(len(points) / 4000)]
    payload = json.dumps(groups, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")
    return ('<section id="measurements"><h2>Measurements</h2><label>Chart<select id="mode"></select></label>'
            '<label>Series<select id="series"></select></label><p id="caption"></p>'
            '<noscript>Open this HTML file in a browser with JavaScript enabled to display the interactive charts.</noscript>'
            '<canvas id="chart" width="1100" height="360"></canvas></section>'
            f'<script type="application/json" id="evidence">{payload}</script>{CHART}')


def publish(root):
    schedule = load(root / "phases.json")
    metadata = load(root / "metadata.json")
    config = load(root / "config.json")
    database = load(root / "database.json")
    phases = schedule["phases"]
    requests, journeys = [list(read_jsonl(root / f"{name}.jsonl")) for name in ("requests", "journeys")]
    groups = defaultdict(list)
    by_name = {phase["name"]: phase for phase in phases}
    for events in (requests, journeys):
        for event in events:
            phase = by_name.get(event["phase"])
            if phase and within(event, phase["start"], phase["end"]):
                groups[(event["phase"], event.get("operation", "journey"), event["outcome"])].append(event["duration_ms"])
    latency, histogram, ecdf = latency_rows(groups)
    windows = measurement_windows(phases, requests, journeys, config["rps_window"])
    time_series, resource = resources(phases, metadata, load(root / "prometheus.json") if (root / "prometheus.json").exists() else {})
    stats = summarize_phases(phases, requests, journeys, windows)
    evaluation = [phase for phase in phases if phase["kind"] == "evaluation"]
    measured_mix = mix(requests, journeys)
    if config["profile"].startswith("endurance") and evaluation:
        start, end = evaluation[0]["start"], evaluation[-1]["end"]
        measured_mix = mix([r for r in requests if within(r, start, end)],
                           [j for j in journeys if within(j, start, end)])
    summary = {
        "schedule": schedule, "throughput": stats, "latency": latency, "resources": resource,
        "database": database, "all_recorded_outcomes": mix(requests, journeys),
        "measured_outcomes": measured_mix,
    }
    (root / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")

    dims = ["phase", "operation", "outcome"]
    exports = {
        "latency-percentiles.csv": (dims + ["samples", *(f"p{p}" for p in PERCENTILES)], latency),
        "latency-histogram.csv": (dims + ["upper_ms", "count"], histogram),
        "latency-cumulative.csv": (dims + ["duration_ms", "request_count", "fraction"], ecdf),
        "rps-windows.csv": (list(windows[0]) if windows else ["phase", "start", "end", "partial"], windows),
        "resources.csv": (["phase", "component", "metric", "time", "value", "unit"], time_series),
    }
    for name, (columns, rows) in exports.items():
        export(root / name, columns, rows)
    files = ("summary.json", "config.json", "metadata.json", "phases.json", "requests.jsonl", "journeys.jsonl",
             *exports, "prometheus.json", "persisted-models.csv", "database.json")
    links = " · ".join(f'<a href="{name}">{name}</a>' for name in files if (root / name).is_file())
    throughput_table = [{"phase": name} | row for name, row in stats.items()]
    resource_table = [
        {"phase": phase, "component": component, "metric": metric} | stats
        for phase, components in resource.items() for component, metrics in components.items()
        for metric, stats in metrics.items()
    ]
    content = (
        f"<p>{links}</p>"
        "<p>Phase statistics include events that start and finish in the phase. Partial windows are excluded from RPS "
        "percentiles. Very short phases may have no resource samples. GPU was unused.</p>"
        + charts(phases, requests, journeys, histogram, ecdf, windows, time_series)
        + "<h2>Phase throughput and errors</h2>" + table(throughput_table, [
            "phase", "seconds", "http_attempts_per_second", "http_success_per_second", "model_creates_per_second",
            "expected_rejections", "expected_rejection_rate", "unexpected_errors", "unexpected_error_rate",
            "unexpected_timeouts", "http_5xx", "successful_journeys", "successful_journeys_per_second",
            "incomplete_journeys", "journey_incomplete_rate", "business_attempts", "achieved_invalid_fraction",
            "requests_crossing_phase",
            "journeys_crossing_phase", "complete_windows", "partial_windows", "low_window_sample",
        ])
        + "<h2>RPS percentiles</h2>" + table([
            {"phase": phase, "rate": rate} | values
            for phase, info in stats.items() for rate, values in info["rps_percentiles"].items()
        ], ["phase", "rate", "p50", "p95", "p99"])
        + "<h2>Measured request mix</h2><pre>" + escape(json.dumps(measured_mix, indent=2)) + "</pre>"
        + "<h2>Latency in milliseconds</h2>" + table(latency, exports["latency-percentiles.csv"][0])
        + "<h2>Resource summary</h2>" + table(resource_table,
                                              ["phase", "component", "metric", "min", "max", "mean", "unit", "samples", "missing"])
        + "<h2>Model persistence</h2><pre>" + escape(json.dumps(database, indent=2)) + "</pre>"
    )
    (root / "report.html").write_text(html(f'Lab 4 · {config["profile"]}', content))
    return summary


def publish_suite(root):
    runs = {path.parent.name: load(path) for path in sorted(root.glob("*/summary.json"))}
    ramp = runs.get("ramp", {}).get("schedule", {}).get("capacity")
    stress_schedule = runs.get("stress", {}).get("schedule", {})
    stress = stress_schedule.get("stress")
    recovery = stress_schedule.get("recovery")
    rows, resource_rows, endurance_mix = [], [], {}
    for name, run in runs.items():
        if not name.startswith("endurance"):
            continue
        metadata = load(root / name / "config.json")
        endurance_mix[name] = run["measured_outcomes"]
        for phase in ("beginning", "end"):
            aggregate = run["throughput"].get(phase, {})
            p95 = {row["operation"]: row["p95"] for row in run["latency"]
                   if row["phase"] == phase and row["outcome"] == "success"}
            for component, metrics in run["resources"].get(phase, {}).items():
                resource_rows.extend({"profile": name, "phase": phase, "component": component,
                                      "metric": metric} | stats for metric, stats in metrics.items())
            rows.append({
                "profile": name, "phase": phase, "users": metadata["users"],
                "qualified_baseline": metadata["baseline_from_ramp"],
                **{f"{op}_p95_ms": p95[op] for op in ("model_list", "project_read") if op in p95},
                "model_create_p95_ms": p95.get("model_create"),
                "rps": aggregate.get("http_attempts_per_second"),
                "model_creates_per_second": aggregate.get("model_creates_per_second"),
                "unexpected_error_rate": aggregate.get("unexpected_error_rate"),
                "expected_rejections": aggregate.get("expected_rejections"),
                "achieved_invalid_fraction": aggregate.get("achieved_invalid_fraction"),
                "total_model_growth": run["database"]["growth"],
            })
    evidence = {"capacity": ramp, "stress": stress, "recovery": recovery, "endurance": rows,
                "endurance_request_mix": endurance_mix, "endurance_resources": resource_rows}
    (root / "summary.json").write_text(json.dumps(evidence, indent=2, allow_nan=False) + "\n")
    content = ('<p><a href="summary.json">Suite summary JSON</a> · '
               '<a href="inputs.json">Run configuration</a></p>')
    profiles = [name for name in runs if (root / name / "report.html").is_file()]
    if profiles:
        first = escape("ramp" if "ramp" in profiles else profiles[0], quote=True)
        links = []
        for name in profiles:
            name = escape(name, quote=True)
            links.append(f'<a href="{name}/report.html#measurements" target="profile-charts">{name}</a> '
                         f'(<a href="{name}/report.html">full report</a>)')
        content += ('<section><h2>Profile charts</h2><nav aria-label="Load profiles">'
                    + ' · '.join(links) + '</nav>'
                    + f'<iframe name="profile-charts" title="Selected profile charts" src="{first}/report.html#measurements"></iframe>'
                    + '</section>')
    if ramp:
        content += "<h2>Capacity</h2><pre>" + escape(json.dumps(ramp, indent=2)) + "</pre>"
    if stress:
        content += "<h2>Stress phases</h2><pre>" + escape(json.dumps(stress, indent=2)) + "</pre>"
    if recovery:
        content += "<h2>Overload and recovery</h2><pre>" + escape(json.dumps(recovery, indent=2)) + "</pre>"
    if rows:
        columns = list(dict.fromkeys(column for row in rows for column in row))
        content += "<h2>Endurance comparison</h2>" + table(rows, columns)
        content += "<h2>Endurance request mix</h2>" + table(
            [{"profile": name} | row for name, row in endurance_mix.items()],
            ["profile", *next(iter(endurance_mix.values())).keys()],
        )
        content += "<h2>Endurance resource comparison</h2>" + table(
            resource_rows, ["profile", "phase", "component", "metric", "min", "max", "mean", "unit", "samples", "missing"],
        )
    (root / "report.html").write_text(html("Lab 4 developer journey benchmark", content))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", type=Path)
    args = parser.parse_args()
    for path in args.suite.glob("*/phases.json"):
        if (path.parent / "database.json").is_file():
            publish(path.parent)
    publish_suite(args.suite)
