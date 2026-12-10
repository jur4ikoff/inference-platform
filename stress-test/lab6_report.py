"""Publish resource comparisons for a Lab 6 measurement matrix."""
from html import escape
from pathlib import Path
import sys

from report import export, html, load, table


COMPARISONS = (
    ("tracing at info", "baseline", "tracing"),
    ("tracing at debug", "logging", "both"),
    ("debug without tracing", "baseline", "logging"),
    ("debug with tracing", "tracing", "both"),
)
METRICS = {"CPU cores": ("cpu_cores", 1), "RAM MiB": ("working_set_bytes", 1024**2)}
KEYS = ["profile", "phase", "users", "component"]
PROFILES = {"ramp", "stress", "endurance-0", "endurance-10", "endurance-20"}
LEVEL_CHARTS = (
    ("total: target", "RPS", "Все попытки HTTP, запросов/с"),
    ("total: system", "CPU cores", "CPU всей системы, ядра"),
    ("total: system", "RAM MiB", "RAM всей системы, МиБ"),
)
SERIES = (("#1454a4", ""), ("#b43b28", "8 4"), ("#16774d", "3 4"), ("#7944a3", "12 4 3 4"))


def total(components, names, metric, divisor):
    values = [components[name][metric]["mean"] for name in names]
    return sum(values) / divisor if values and all(value is not None for value in values) else None


def rows_for(path):
    summary, metadata, config = (load(path / filename) for filename in ("summary.json", "metadata.json", "config.json"))
    containers = metadata["containers"]
    groups = {name: [name] for name in containers}
    for group in ("target", "monitor"):
        groups[f"total: {group}"] = [name for name, cfg in containers.items() if cfg["cpu_group"] == group]
    groups["total: system"] = groups["total: target"] + groups["total: monitor"]
    for phase in summary["schedule"]["phases"]:
        if phase["kind"] != "evaluation":
            continue
        name = phase["name"]
        metrics = summary["resources"][name]
        traffic = summary["throughput"][name]
        for component, members in groups.items():
            yield {
                "profile": config["profile"], "phase": name, "users": phase["target_users"],
                "component": component, "seconds": traffic["seconds"], "RPS": traffic["http_attempts_per_second"],
                "successful RPS": traffic["http_success_per_second"],
                "unexpected error rate": traffic["unexpected_error_rate"],
                "status": phase.get("status"),
                "model create p95 ms": (phase.get("p95_ms") or {}).get("model_create"),
                "model list p95 ms": (phase.get("p95_ms") or {}).get("model_list"),
                "min CPU samples": min(metrics[member]["cpu_cores"]["samples"] for member in members),
                "min RAM samples": min(metrics[member]["working_set_bytes"]["samples"] for member in members),
            } | {label: total(metrics, members, *metric) for label, metric in METRICS.items()}


def mode_label(settings):
    tracing = "вкл." if settings["tracing"] else "выкл."
    return f'{settings["log_level"]}, трейсинг {tracing}'


def load_level_summary(users, profile, phase, rows, changes, modes):
    columns = ["Режим", "Все запросы/с", "Успешные запросы/с", "CPU всей системы, ядра",
               "RAM всей системы, МиБ", "CPU приложения, ядра", "RAM приложения, МиБ",
               "CPU мониторинга, ядра", "RAM мониторинга, МиБ", "Неожиданные ошибки, %"]
    results = []
    for mode, settings in modes.items():
        target = rows.get((mode, "total: target"))
        monitor = rows.get((mode, "total: monitor"), {})
        system = rows.get((mode, "total: system"), {})
        if target is None:
            continue
        error_rate = target["unexpected error rate"]
        results.append(dict(zip(columns, (
            mode_label(settings), target["RPS"], target["successful RPS"],
            system.get("CPU cores"), system.get("RAM MiB"),
            target["CPU cores"], target["RAM MiB"], monitor.get("CPU cores"), monitor.get("RAM MiB"),
            100 * error_rate if error_rate is not None else None,
        ))))

    deltas = {(row["comparison"], row["component"], row["metric"]): row["delta"] for row in changes
              if (row["users"], row["profile"], row["phase"]) == (users, profile, phase)}
    conclusions = []
    for comparison, label in (
        ("tracing at info", "При включении трейсинга с обычными логами"),
        ("debug without tracing", "При переходе на расширенные логи с выключенным трейсингом"),
    ):
        cpu = deltas.get((comparison, "total: system", "CPU cores"))
        memory = deltas.get((comparison, "total: system", "RAM MiB"))
        if cpu is not None and memory is not None:
            figures = f"{cpu:+.3f} ядра, {memory:+.1f} МиБ".replace(".", ",")
            conclusions.append(f"<li>{label} разница в ресурсах всей системы составила {figures}.</li>")
    targets = [row for (_, component), row in rows.items() if component == "total: target"]
    if all(row["unexpected error rate"] == 0 for row in targets):
        conclusions.append("<li>Неожиданных HTTP-ошибок не было.</li>")
    for row in targets:
        if row["status"] == "degraded":
            delays = ", ".join(f"{label} {row[column]:.0f} мс" for label, column in (
                ("создание", "model create p95 ms"), ("список", "model list p95 ms"),
            ) if row[column] is not None)
            label = mode_label(modes[row["mode"]])
            note = f". p95 операций с моделями — {delays}" if delays else ""
            conclusions.append(f"<li>Превышены пороги ЛР 4 в режиме «{label}»{note}.</li>")
    phase_label = "пик стресс-теста" if profile == "stress" else "ступень набора нагрузки"
    cpu_samples = min(row["min CPU samples"] for row in rows.values())
    ram_samples = min(row["min RAM samples"] for row in rows.values())
    return (
        f'<section><h2>{users} пользователей</h2><p>Фаза — {phase_label}.</p>'
        f'<ul>{"".join(conclusions)}</ul>' + table(results, columns)
        + f'<p>Минимум на контейнер — интервалы CPU ({cpu_samples}) и выборки RAM ({ram_samples}).</p></section>'
    )


def load_chart(levels, modes, component, metric, title):
    users = sorted(levels)
    series = {
        mode: [levels[count].get((mode, component), {}).get(metric) for count in users] for mode in modes
    }
    values = [value for points in series.values() for value in points if value is not None]
    if not values:
        return ""
    top = max(values) * 1.1 or 1
    left, right, ceiling, floor = 54, 394, 16, 164

    def x(count):
        return left + (right - left) * count / users[-1]

    def y(value):
        return floor - (floor - ceiling) * value / top

    grid = []
    for level in range(5):
        value = top * level / 4
        vertical = y(value)
        grid.append(f'<path d="M{left} {vertical:.2f}H{right}" stroke="#d5dbe5"/>'
                    f'<text x="{left - 7}" y="{vertical + 4:.2f}" text-anchor="end">{value:.3g}</text>')
    for count in users:
        grid.append(f'<text x="{x(count):.2f}" y="{floor + 20}" text-anchor="middle">{count}</text>')

    traces = []
    for (mode, points), (color, dashes) in zip(series.items(), SERIES):
        commands = []
        circles = []
        previous = None
        for count, value in zip(users, points):
            if value is None:
                previous = None
                continue
            horizontal, vertical = x(count), y(value)
            commands.append(f'{"L" if previous is not None else "M"}{horizontal:.2f} {vertical:.2f}')
            tip = escape(f"{mode_label(modes[mode])} · {count} пользователей · {value:.3g}")
            circles.append(f'<circle cx="{horizontal:.2f}" cy="{vertical:.2f}" r="3" fill="{color}">'
                           f"<title>{tip}</title></circle>")
            previous = value
        traces.append(f'<path d="{" ".join(commands)}" fill="none" stroke="{color}" stroke-width="2" '
                      f'stroke-dasharray="{dashes}"/>' + "".join(circles))
    return (
        f'<figure style="margin:0"><figcaption>{title}</figcaption>'
        f'<svg viewBox="0 0 420 214" width="100%" role="img" aria-label="{title} по числу пользователей">'
        '<g font-size="12" fill="#17233a">' + "".join(grid + traces)
        + '<text x="224" y="207" text-anchor="middle">Пользователи</text></g></svg></figure>'
    )


def load_summary(rows, changes, modes):
    phases = {}
    for row in rows:
        users, profile, phase = (row[key] for key in ("users", "profile", "phase"))
        if profile == "ramp" or (profile, phase) == ("stress", "peak"):
            phases.setdefault(users, {}).setdefault((profile, phase), {})[row["mode"], row["component"]] = row
    levels = {}
    sections = []
    for users, options in sorted(phases.items()):
        (profile, phase), measurements = max(options.items(), key=lambda item: (item[0][0] == "stress", item[0]))
        levels[users] = measurements
        sections.append(load_level_summary(users, profile, phase, measurements, changes, modes))
    if not levels:
        return ""
    legend = " · ".join(f'<span style="color:{color}">{mode_label(settings)}</span>'
                        for settings, (color, _) in zip(modes.values(), SERIES))
    charts = "".join(load_chart(levels, modes, *chart) for chart in LEVEL_CHARTS)
    return (
        '<h2>Изменение нагрузки с числом пользователей</h2>'
        '<p>Точки взяты со ступеней набора нагрузки и пика стресс-теста. '
        'При совпадении числа пользователей показан пик.</p>'
        '<p>График RPS показывает число HTTP-попыток, начавшихся и завершившихся в измеряемой фазе, '
        'делённое на её длительность. В него входят успешные и ошибочные запросы. '
        'Успешные запросы в секунду приведены отдельно в таблицах.</p>'
        '<p>CPU и RAM всей системы суммируются по контейнерам приложения и мониторинга. '
        'В CSV есть отдельная строка для генератора нагрузки Locust.</p>'
        f'<p>{legend}</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%, 300px),1fr));'
        f'gap:1rem">{charts}</div>' + "".join(sections)
    )


def publish(root):
    matrix = load(root / "matrix.json")
    modes = matrix["modes"]
    runs = {mode: sorted((root / mode).glob("*/report.html")) for mode in modes}
    expected_profiles = set(matrix.get("profiles", PROFILES))
    profiles = {mode: sorted(path for path in (root / mode).glob("*/*/summary.json")
                             if path.parent.name in expected_profiles) for mode in modes}
    complete = all({path.parent.name for path in paths} == expected_profiles for paths in profiles.values())
    rows = [{"mode": mode} | row for mode, paths in profiles.items() for path in paths for row in rows_for(path.parent)]
    index = {tuple(row[key] for key in ["mode", *KEYS]): row for row in rows}
    changes = []
    for label, before, after in COMPARISONS:
        for row in rows:
            if row["mode"] != before:
                continue
            key = tuple(row[key] for key in KEYS)
            other = index.get((after, *key))
            if other is None:
                continue
            for metric in METRICS:
                start, end = row[metric], other[metric]
                delta = end - start if start is not None and end is not None else None
                changes.append(dict(zip(KEYS, key)) | {
                    "comparison": label, "metric": metric, "before": start, "after": end, "delta": delta,
                    "delta %": 100 * delta / start if delta is not None and start else None,
                    "RPS before": row["RPS"], "RPS after": other["RPS"],
                })
    measurements = ["mode", *KEYS, "seconds", "RPS", "successful RPS", "unexpected error rate",
                    "status", "model create p95 ms", "model list p95 ms", *METRICS,
                    "min CPU samples", "min RAM samples"]
    comparisons = [*KEYS, "comparison", "metric", "before", "after", "delta", "delta %", "RPS before", "RPS after"]
    export(root / "measurements.csv", measurements, rows)
    export(root / "comparisons.csv", comparisons, changes)
    links = " · ".join(f'<a href="{escape(path.relative_to(root).as_posix())}">{escape(mode)}</a>'
                       for mode, paths in runs.items() for path in paths)
    body = (
        f'<p>Сценарии ЛР 4 · {"сокращённый" if matrix["short"] else "штатный"} прогон · '
        f'профилей {sum(map(len, profiles.values()))} из {len(modes) * len(expected_profiles)}.'
        f'{"" if complete else " Прогон неполный."}</p>'
        + load_summary(rows, changes, modes)
        + '<p><a href="measurements.csv">Замеры по контейнерам</a> · '
          '<a href="comparisons.csv">Сравнения по всем фазам</a></p>'
        + (f'<details><summary>Отчёты и графики по режимам</summary><p>{links}</p></details>' if links else "")
    )
    (root / "report.html").write_text(html("Лабораторная работа № 6", body))


if __name__ == "__main__":
    publish(Path(sys.argv[1]).resolve())
