"""ATRI offline cache report. Reads UTF-8 logs only, prints aggregate numbers only.

    python cache_report.py path/to/atri_log_ --legacy --until "12-21 16:33:59"
    python cache_report.py path/to/atri_log_ --since "12-21 17:00:00"

Times use the log's own MM-DD HH:MM:SS. Pass paths for distinct log files.
The legacy parser uses one row per chat step, never one row per API request.
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path


HEADER = re.compile(r"^(\d\d-\d\d \d\d:\d\d:\d\d) \[\w+\] ([^|]+)\| (.*)")
STEP = re.compile(r"^\[([0-9a-f]{32})\](.*)")
SUM = re.compile(r"^(?:聊天上下文总结完成|私聊上下文总结完成 user:)\s*(\d+)")
HIT = re.compile(r"^前缀缓存命中 (\d+)/(\d+)")


def records(path, start, end):
    with path.open(encoding="utf-8-sig", errors="replace") as lines:
        for number, line in enumerate(lines, 1):
            match = HEADER.match(line)
            if match and start <= match[1] <= end:
                yield number, match[1], match[2].strip(), match[3]


def legacy(events):
    """Conservative pairing within a file. No joins through an MCP resync or unknown identity."""
    steps = {}
    trigger = None
    epoch = 0
    hits = 0
    for i, stamp, logger, body in events:
        if "MCP 工具已同步" in body:
            epoch += 1
            trigger = None
        if logger.endswith(".InitChat") and body.startswith("Group ") and "preparing to respond" in body:
            ident = re.search(r"\buser (\d+)", body, re.I)
            trigger = ident[1] if ident else None
            continue
        match = STEP.match(body)
        if not match:
            continue
        key, text = match.groups()
        if text.startswith(("群LLM聊天json处理", "私聊LLM聊天json处理")):
            scene = "G" if text.startswith("群") else "P"
            if scene == "G":
                user, trigger = trigger, None
            else:
                ident = re.search(r"user:\s*(\d+)", text)
                user = ident[1] if ident else None
            steps[key] = dict(user=user, scene=scene, epoch=epoch, stamp=stamp, start=i, end=0,
                              summary=0, fallback=False, retry=False, overlap=False)
        if HIT.match(text):
            hits += 1
        if key not in steps:
            continue
        row = steps[key]
        if text.startswith(("群聊天", "私聊")) and "总结" not in text and (
                re.search("出.*错", text) or "备用api" in text):
            row["fallback"] = True
        if text.startswith("返回json解析不正确"):
            row["retry"] = True
        if m := SUM.match(text):
            row["summary"] = i
            if row["user"] and row["user"] != m[1]:
                raise ValueError(f"Trigger/summary mismatch at line {i}")
            row["user"] = m[1]
        if m := HIT.match(text):
            c, p = map(int, m.groups())
            kind = "Z" if c == 0 else "S" if 13000 <= c < 14000 else "H" if c >= .75*p else "?"
            row.update(cached=c, prompt=p, end=i, kind=kind, finish=stamp)
    rows = [a for a in steps.values() if a["end"] and a["prompt"] > 0]
    if len(rows) != hits:
        print("Unpaired old usage rows excluded:", hits - len(rows))
    last, active = {}, defaultdict(list)
    for a in rows:
        a.update(run=int(bool(a["summary"])), previous=None)
        if not a["user"]:
            continue
        key = a["epoch"], a["user"]
        if prev := last.get(key):
            a["previous"] = prev
            if a["summary"]:
                a["run"] += prev["run"]
        last[key] = a
        active[key] = [b for b in active[key] if max(b["summary"], b["end"]) >= a["start"]]
        for b in active[key]:
            a["overlap"] = b["overlap"] = True
        active[key].append(a)
    return rows


def rate(rows):
    prompt = sum(r["prompt"] for r in rows)
    cached = sum(r["cached"] for r in rows)
    return f"{cached / prompt:.2%} ({cached}/{prompt})" if prompt else "n/a"


def legacy_report(rows):
    def show(title, selected):
        kinds = Counter(a["kind"] for a in selected)
        counts = "/".join(str(kinds[k]) for k in "HSZ?")
        print(f"{title:<29} n={len(selected):3} H/S/Z/?={counts:>12}  {rate(selected)}")

    print("LEGACY | one final usage per step. Z includes unknown cache data logged as zero.")
    show("All", rows)
    primary = [a for a in rows if not a["fallback"]]
    show("No logged fallback", primary)
    for scene in "GP":
        show("No logged fallback " + scene, [a for a in primary if a["scene"] == scene])
    print("Fallback ends", [a["finish"] for a in rows if a["fallback"]])
    print("Summary steps", sum(bool(a["summary"]) for a in rows), "consecutive", sum(a["run"] >= 2 for a in rows),
          "max run", max((a["run"] for a in rows), default=0))
    long = [a for a in rows if a["prompt"] > 40000]
    print("Summaries with prompt >40000", sum(bool(a["summary"]) for a in long), "/", len(long))
    print("Summaries with prompt <=40000", sum(bool(a["summary"]) and a["prompt"] <= 40000 for a in rows),
          "/", len(rows) - len(long))
    def eligible(a):
        return a and not (a["fallback"] or a["overlap"] or a["retry"])
    strict = [a for a in rows if eligible(a) and eligible(a["previous"])]
    show("Eligible adjacent pairs", strict)
    for did_sum in [True, False]:
        part = [a for a in strict if bool(a["previous"]["summary"]) == did_sum]
        title = "Prev SUM" if did_sum else "Prev no SUM"
        show(title, part)
        for direction in ("GG", "PP", "switch"):
            show(title + " " + direction, [
                a for a in part if (a["previous"]["scene"] + a["scene"] == direction
                                    or (direction == "switch" and a["previous"]["scene"] != a["scene"]))])


def parse_http(events):
    decoder = json.JSONDecoder()
    rows = {}
    history = Counter()
    for _, _, _, body in events:
        if body.startswith("cache_history "):
            if state := re.search(r"\bstate=(\w+)", body):
                history[state[1]] += 1
        if not body.startswith("cache_http {"):
            continue
        try:
            data, _ = decoder.raw_decode(body[len("cache_http "):])
            rows[data["step"], data["seq"]] = data
        except (ValueError, KeyError, TypeError):
            history["bad_http_row"] += 1
    return rows, history


def http_report(by_id, history):
    def valid(row):
        p, c = row.get("prompt"), row.get("cached")
        return type(p) is int and p > 0 and type(c) is int and 0 <= c <= p

    def show(name, rows):
        if not rows:
            return
        usable = [a for a in rows if valid(a)]
        z = sum(a["cached"] == 0 for a in usable)
        money = [r["cost_usd"] for r in rows if type(r.get("cost_usd")) in (int, float)]
        print(f"  {name:<24} n={len(rows):4} zero={z}/{len(usable)} unknown/invalid={len(rows)-len(usable)} "
              f"hit={rate(usable)} errors={sum('error' in r for r in rows)} "
              f"cost_seen_usd={sum(money):.6f} ({len(money)}/{len(rows)})")
        if name == "all":
            fields = ("input", "read", "write5m", "write1h")
            billed = [a for a in rows if all(type(a.get(k)) is int and a[k] >= 0 for k in fields)]
            total = sum(a[k] for a in billed for k in fields)
            if total:
                print(f"  OC billed token read fraction={sum(a['read'] for a in billed)/total:.2%} "
                      f"coverage={len(billed)}/{len(rows)}")
            if usable:
                step_count = len({r["step"] for r in usable})
                print("  observed uncached per step with data",
                      round(sum(r["prompt"] - r["cached"] for r in usable) / step_count, 1),
                      "steps with at least one valid observation", step_count)
    print("HTTP | counts per actual chat POST. Segments may overlap. Use all for totals.")
    print("History events", dict(history))
    groups = defaultdict(list)
    for r in by_id.values():
        groups[r.get("provider"), r.get("model"), r.get("fallback")].append(r)
    for num, (key, rows) in enumerate(groups.items(), 1):
        print(f"Route {num}, model={key[1]}, fallback={key[2]}")
        show("all", rows)
        first = [r for r in rows if r["seq"] == 1]
        show("first", first)
        show("tool follow-up", [r for r in rows if r["tool_round"]])
        show("any retry", [r for r in rows if r["json_retry"] or r["model_retry"] or r["http_retry"]])
        parts = defaultdict(list)
        for r in first:
            prev = by_id.get((r.get("prev_step"), r.get("prev_seq")))
            if not prev or "prefix_error" in r or "prefix_error" in prev or not prev.get("base_n"):
                continue
            if any(prev.get(k) != r.get(k) for k in ("tools", "system", "params")):
                bucket = "settings changed"
            elif r.get("common_n", -1) < prev["base_n"]:
                bucket = "old history differs"
            else:
                bucket = "old history held"
            parts[bucket].append(r)
            if r["scene"] != prev["scene"]:
                parts["scene switch"].append(r)
        for title, selected in parts.items():
            show(title, selected)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("logs", nargs="+", type=Path)
    cli.add_argument("--since", default="")
    cli.add_argument("--until", default="99-99 99:99:99")
    cli.add_argument("--legacy", action="store_true", help="parse old step logs instead of cache_http")
    args = cli.parse_args()
    rows, by_id, history = [], {}, Counter()
    for path in args.logs:
        events = records(path, args.since, args.until)
        if args.legacy:
            rows.extend(legacy(events))
        else:
            found, counter = parse_http(events)
            by_id.update(found)
            history.update(counter)
    if args.legacy:
        legacy_report(rows)
    elif by_id:
        http_report(by_id, history)
    else:
        print("No cache_http records. Use --legacy for old logs.")


if __name__ == "__main__":
    main()
