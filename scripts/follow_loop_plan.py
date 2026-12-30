#!/usr/bin/env python3
"""Continuous following loop planner (read-only, standard library only).

Turns signals you already have into today's follow / unfollow plan. It never touches an account:
review the plan, then act with `batch_unfollow_safe.js` (or by hand) in small batches.

Inputs (JSON, see samples/loop/):
  --config     principles: source priority, caps, thresholds, probation window
  --following  accounts you follow now: [{"handle", "last_post_days", "verdict", "confidence",
               "prev_verdict", "contribution", "noise_days", "protected"}]
               verdict/confidence come from your own judge (rules, a model, or you):
               keep | offtopic | spam | relay
  --candidates accounts you might follow: [{"handle", "source", "why"}]
  --actions    your action log, one JSON per line: {"at", "handle", "action": follow|unfollow, "ok", "source"}

Output: plan JSON on stdout (or Markdown with --format md). Principles: docs/follow-principles.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
DEFAULTS = {
    "source_priority": ["project", "official", "proven", "interaction", "quoted"],
    "probation_sources": ["proven", "interaction"],
    "probation_days": [30, 45],
    "inactive_days": 60,
    "noise_days": 3,
    "follow_daily": 5,
    "unfollow_daily": 10,
    "following_cap": 800,
}
LABEL = {"inactive": "no post for {n}+ days", "offtopic": "recent posts are off your topics",
         "spam": "mostly ads / shilling / engagement bait", "relay": "mostly reposts others, never useful to you",
         "noise": "judged noise in your timeline on {n}+ days, never useful", "probation": "followed {n} days ago, contributed nothing since"}


def normalize_handle(raw) -> str:
    if not isinstance(raw, str):
        return ""
    handle = raw.strip().lstrip("@").strip()
    return handle if HANDLE.fullmatch(handle) else ""


def number(value, default=None):
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            try:
                value = float(value)
            except ValueError:
                return default
    return value if isinstance(value, float) and math.isfinite(value) else default


def validated_config(overrides: dict) -> dict:
    cfg = {**DEFAULTS, **overrides}
    for key in ("inactive_days", "noise_days", "follow_daily", "unfollow_daily", "following_cap"):
        value = number(cfg[key])
        if value is None:
            raise ValueError(f"{key} must be a finite number")
        if key in ("follow_daily", "unfollow_daily", "following_cap"):
            if value != int(value):
                raise ValueError(f"{key} must be an integer")
            value = int(value)
        cfg[key] = value
    window = cfg["probation_days"]
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        raise ValueError("probation_days must contain two numbers")
    lo, hi = map(number, window)
    if lo is None or hi is None or lo > hi:
        raise ValueError("probation_days must contain two finite numbers with minimum <= maximum")
    cfg["probation_days"] = [lo, hi]
    for key in ("source_priority", "probation_sources"):
        if not isinstance(cfg[key], (list, tuple)) or not all(isinstance(x, str) for x in cfg[key]):
            raise ValueError(f"{key} must be a list of source names")
    return cfg


def action_time(raw) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    # Expand basic ISO dates and times for Python 3.9's fromisoformat.
    raw = re.sub(r"^(\d{4})(\d{2})(\d{2})(?=$|[Tt ])", r"\1-\2-\3", raw)
    raw = re.sub(r"([Tt ])(\d{2})(\d{2})(\d{2})", r"\1\2:\3:\4", raw)
    raw = re.sub(r"(?<=\d\d:\d\d:\d\d)[.,](\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), raw)
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        stamp = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def completed_today(actions: list[dict], action: str, today: dt.date) -> int:
    return sum(1 for a in actions if isinstance(a, dict) and a.get("ok") is True
               and a.get("action") == action and (stamp := action_time(a.get("at"))) is not None
               and stamp.date() == today)


def unfollow_plan(following: list[dict], actions: list[dict], cfg: dict, today: dt.date) -> list[dict]:
    """Unfollow candidates with a reason, strongest evidence first. Protected accounts never appear."""
    remaining = cfg["unfollow_daily"] - completed_today(actions, "unfollow", today)
    last = {}
    for index, a in enumerate(actions):
        if not isinstance(a, dict) or a.get("ok") is not True or a.get("action") not in ("follow", "unfollow"):
            continue
        key = normalize_handle(a.get("handle")).lower()
        if not key:
            continue
        stamp = action_time(a.get("at"))
        previous = last.get(key)
        # Dated records always win. Iteration order breaks ties, including two missing dates.
        if previous and previous[0] is not None and (stamp is None or stamp < previous[0]):
            continue
        last[key] = (stamp, index, a)

    excluded = {normalize_handle(acc.get("handle")).lower() for acc in following
                if isinstance(acc, dict) and acc.get("protected")}
    out = []
    for acc in following:
        if not isinstance(acc, dict):
            continue
        h = normalize_handle(acc.get("handle"))
        key = h.lower()
        if not h or key in excluded:
            continue
        v, conf = acc.get("verdict"), acc.get("confidence")
        contrib = number(acc.get("contribution"), 0)
        days = number(acc.get("last_post_days"))
        reason = ""
        if days is not None and days > cfg["inactive_days"]:
            reason = LABEL["inactive"].format(n=cfg["inactive_days"])
        elif v in ("offtopic", "spam") and (conf == "high" or (conf == "medium" and acc.get("prev_verdict") == v)):
            reason = LABEL[v]
        elif v == "relay" and conf == "high" and contrib == 0:
            reason = LABEL["relay"]
        elif number(acc.get("noise_days"), 0) >= cfg["noise_days"] and contrib == 0:
            reason = LABEL["noise"].format(n=cfg["noise_days"])
        elif key in last and contrib == 0:
            stamp, _, record = last[key]
            if stamp and record["action"] == "follow" and record.get("source") in cfg["probation_sources"]:
                age = (today - stamp.date()).days
                lo, hi = cfg["probation_days"]
                if lo <= age <= hi:
                    reason = LABEL["probation"].format(n=age)
        if reason:
            excluded.add(key)
            out.append({"handle": h, "reason": reason})
    return out[: max(0, remaining)]


def following_handles(following: list[dict]) -> set[str]:
    return {h.lower() for a in following if isinstance(a, dict) and (h := normalize_handle(a.get("handle")))}


def follow_plan(following: list[dict], candidates: list[dict], cfg: dict, unfollows: int, used_today: int) -> list[dict]:
    """Candidates by source priority, deduplicated, within the daily cap and the total following cap."""
    have = following_handles(following)
    rank = {s: i for i, s in enumerate(cfg["source_priority"])}
    seen, ordered = set(), []
    eligible = (c for c in candidates if isinstance(c, dict)
                and isinstance(c.get("source"), str) and c["source"] in rank)
    for c in sorted(eligible, key=lambda c: rank[c["source"]]):
        h = normalize_handle(c.get("handle"))
        if not h or h.lower() in have or h.lower() in seen:
            continue
        seen.add(h.lower())
        why = c.get("why")
        if why is None or (isinstance(why, float) and not math.isfinite(why)):
            why = ""
        ordered.append({"handle": h, "source": c["source"], "why": str(why)})
    room = min(cfg["follow_daily"] - used_today, cfg["following_cap"] - (len(have) - unfollows))
    return ordered[: max(0, room)]


def build(cfg: dict, following: list[dict], candidates: list[dict], actions: list[dict], today: dt.date) -> dict:
    cfg = validated_config(cfg)
    have = following_handles(following)
    used = completed_today(actions, "follow", today)
    drop = unfollow_plan(following, actions, cfg, today)
    add = follow_plan(following, candidates, cfg, len(drop), used)
    return {"date": today.isoformat(), "following": len(have), "following_cap": cfg["following_cap"],
            "unfollow": drop, "follow": add, "note": "plan only: review it, then act in small batches"}


def single_line(value) -> str:
    # Preserve ordinary spaces in existing single-line reasons.
    return re.sub(r"\s+", lambda m: " " if m[0].strip(" ") else m[0], str(value))


def to_md(plan: dict) -> str:
    lines = [f"# Following loop plan {plan['date']}", "",
             f"Following {plan['following']} (cap {plan['following_cap']}). Plan only, nothing was clicked.", "",
             f"## Unfollow ({len(plan['unfollow'])})", ""]
    lines += [f"- @{x['handle']}: {x['reason']}" for x in plan["unfollow"]] or ["- (none)"]
    lines += ["", f"## Follow ({len(plan['follow'])})", ""]
    lines += [f"- @{x['handle']} [{x['source']}] {single_line(x['why'])}".rstrip() for x in plan["follow"]] or ["- (none)"]
    lines += ["", "---", "x-following-audit by [@runes_leo](https://x.com/runes_leo). Useful? A star or a follow is welcome, never required."]
    return "\n".join(lines) + "\n"


def read_json(path: str | None, default):
    if not path:
        return default
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if isinstance(default, (dict, list)) and not isinstance(value, type(default)):
        expected = "object" if isinstance(default, dict) else "array"
        raise ValueError(f"{path}: expected a JSON {expected}")
    return value


def read_jsonl(path: str | None) -> list[dict]:
    if not path or not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
            if isinstance(record, dict):
                out.append(record)
        except ValueError:
            continue
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Plan today's follow / unfollow actions from your own signals (read-only).")
    ap.add_argument("--config")
    ap.add_argument("--following", required=True)
    ap.add_argument("--candidates")
    ap.add_argument("--actions")
    ap.add_argument("--today", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--format", choices=("json", "md"), default="json")
    args = ap.parse_args(argv)
    try:
        today = dt.date.fromisoformat(args.today) if args.today is not None else dt.date.today()
        plan = build(read_json(args.config, {}), read_json(args.following, []), read_json(args.candidates, []),
                     read_jsonl(args.actions), today)
        output = (to_md(plan) if args.format == "md" else
                  json.dumps(plan, ensure_ascii=False, indent=1, allow_nan=False) + "\n")
    except (OSError, ValueError) as exc:
        print(f"error: {single_line(exc)}", file=sys.stderr)
        return 2
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
