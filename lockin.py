#!/usr/bin/env python3
"""lockin - study tracker that locks your laptop while you study (Hyprland or Windows, plus a browser extension).

  lockin daemon                         run the enforcer + dashboard (systemd does this)
  lockin timer 50 [-s Physics]          countdown; at zero it keeps counting up, still locked
  lockin countup [--min 1h] [-s Maths]  count up, locked until you stop (after the minimum)
  lockin pomo [--focus 50 --break 10]   forced pomodoro
  lockin quick                          start a session like your last one (or show the one running)
  lockin break [--break 10 --next 50]   start a pomodoro break (after study time is up)
  lockin break-or-resume                start the break when a block is done, or end a break early
  lockin subject Chemistry              switch subject mid-session
  lockin next-subject                   switch to the next subject in your list
  lockin min 90                         set this block's minimum (raising is free)
  lockin extend 15                      add 15 min to the minimum
  lockin stop                           stop (free after the minimum, password before)
  lockin status | stats | report [--weeks-ago 1]
  lockin export sessions|subjects|days  CSV to stdout
  lockin waybar [--follow]              JSON for a Waybar custom module
  lockin passwd | sudo lockin harden
"""
import argparse
import csv
import fnmatch
import getpass
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta
from datetime import time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("lockin needs Python 3.11+")
import tomllib

WINDOWS = sys.platform == "win32"
HOME = Path.home()
if WINDOWS:
    # %APPDATA%\lockin for settings, %LOCALAPPDATA%\lockin for the app, state and the session copy
    CONFIG_DIR = Path(os.environ.get("APPDATA") or HOME / "AppData/Roaming") / "lockin"
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData/Local") / "lockin"
    STATE_DIR = DATA_DIR / "state"
else:
    CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "lockin"
    STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "lockin"
    DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "lockin"
CONFIG_FILE = CONFIG_DIR / "config.toml"
SETTINGS_FILE = CONFIG_DIR / "settings.json"     # written by the Settings page, merged over config.toml
BACKUP_DIR = CONFIG_DIR / "backups"
USER_SECRET = CONFIG_DIR / "secret.json"
SYSTEM_SECRET = (Path(os.environ.get("ProgramData") or "C:/ProgramData") / "lockin/secret.json" if WINDOWS
                 else Path("/etc/lockin/secret.json"))
SESSION_FILE = STATE_DIR / "session.json"
SESSION_COPY = DATA_DIR / ".session-copy.json"   # second sealed copy, see State._load
SEAL_KEY_FILE = STATE_DIR / ".seal-key"
HISTORY_FILE = STATE_DIR / "history.jsonl"
SUBJECTS_FILE = STATE_DIR / "subjects.json"
NOTIFIED_FILE = STATE_DIR / "notified.json"
LAST_FILE = STATE_DIR / "last.json"
SELF = Path(__file__).resolve()
WEB_DIR = SELF.parent / "web"
WEB_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/settings": ("settings.html", "text/html; charset=utf-8"),
    "/settings.html": ("settings.html", "text/html; charset=utf-8"),
    "/lockin.css": ("lockin.css", "text/css; charset=utf-8"),
}
STOP_PHRASE = "i am choosing to quit"
HEARTBEAT_GRACE = 90
STREAK_MIN = 20 * 60          # with no daily goal, a day counts toward the streak with 20+ min
GAP = 45                      # seconds lockin can be down before that time stops counting
DAEMON_STARTED = time.time()
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MODES = ("timer", "countup", "pomodoro")
MODE_NAMES = {"timer": "timer", "countup": "count-up", "pomodoro": "pomodoro"}
YOUTUBE_MODES = ("clean", "whitelist", "off")
_MOD = "CTRL ALT" if WINDOWS else "SUPER ALT"  # Windows itself uses most Win+Alt combinations
DESKTOP_DEFAULTS = {"waybar": not WINDOWS, "keybinds": False, "bind_quick": f"{_MOD}, L",
                    "bind_break": f"{_MOD}, B", "bind_subject": f"{_MOD}, S"}
KEY_ACTIONS = {"bind_quick": "quick", "bind_break": "break-or-resume", "bind_subject": "next-subject"}
PLATFORM = "windows" if WINDOWS else "linux"
RESTART_HINT = "schtasks /run /tn lockin" if WINDOWS else "systemctl --user restart lockin"


# ---------------------------------------------------------------- small helpers

def human(sec):
    """4 h / 4 h 5 min / 25 min"""
    h, m = divmod(round(max(0, sec) / 60), 60)
    return (f"{h} h {m} min" if m else f"{h} h") if h else f"{m} min"


def clock(sec):
    """1:05:09 / 25:00"""
    sec = max(0, int(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_atomic(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        tmp.chmod(mode)
    for attempt in range(5):
        try:
            return tmp.replace(path)
        except PermissionError:  # Windows: antivirus or the search indexer can hold the file for a moment
            if not WINDOWS or attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def whole(value, what="Minutes"):
    """Parse a number from a request body into an int, with a readable error."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a number.")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number.") from None
    if not math.isfinite(n):
        raise ValueError(f"{what} must be a number.")
    return int(n)


def cfg_num(value, default, lo, hi):
    """Read a number from the config, falling back to the default if it's nonsense."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, n))


def str_list(value):
    return [str(x) for x in value] if isinstance(value, list) else []


# ---------------------------------------------------------------- config

class ConfigError(ValueError):
    pass


def _read_toml():
    try:
        with open(CONFIG_FILE, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"No config at {CONFIG_FILE}. Run install.sh first.") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{CONFIG_FILE} has a mistake: {e}. Fix it and try again.") from None
    except OSError as e:
        raise ConfigError(f"Can't read {CONFIG_FILE}: {e.strerror}.") from None


def _read_overrides():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{SETTINGS_FILE} is broken ({e}). Delete it or copy one back from {BACKUP_DIR}.") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{SETTINGS_FILE} is broken. Delete it or copy one back from {BACKUP_DIR}.")
    return data


def deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config():
    """config.toml with the Settings page's settings.json merged over it.
    Raises ConfigError (a ValueError) with a readable message if either is broken."""
    return deep_merge(_read_toml(), _read_overrides())


def load_config_or_defaults():
    """For the daemon: a broken or deleted config must never stop enforcement of a
    running session, so use whatever still loads and report the problem."""
    cfg, errs = {}, []
    try:
        cfg = _read_toml()
    except ConfigError as e:
        errs.append(str(e))
    try:
        cfg = deep_merge(cfg, _read_overrides())
    except ConfigError as e:
        errs.append(str(e))
    return cfg, " ".join(errs) or None


def build_rules(cfg, profile):
    """Merge [always] with one profile. Frozen into the session, so config edits
    mid-session change nothing until the next one."""
    profiles = cfg.get("profiles", {})
    if profile not in profiles:
        raise ValueError(f"There's no profile called \"{profile}\". You have: {', '.join(profiles) or 'none'}.")
    a, p = cfg.get("always", {}), profiles[profile]

    def merge(key):
        return sorted({x.lower() for x in str_list(a.get(key)) + str_list(p.get(key))})

    return {
        "allow_sites": merge("allow_sites"),
        "blocked_apps": merge("blocked_apps"),
        "blocked_windows": merge("blocked_windows"),
        "allowed_windows": [x.lower() for x in str_list(p.get("allowed_windows"))],
        "browser_classes": [x.lower() for x in str_list(a.get("browser_classes"))],
        "youtube": {
            "mode": p.get("youtube", "clean"),
            "search": p.get("youtube_search", True),
            "channels": [c.lower() for c in str_list(p.get("youtube_channels"))],
            "playlists": str_list(p.get("youtube_playlists")),
            "videos": str_list(p.get("youtube_videos")),
        },
    }


def pomo_defaults(cfg):
    p = cfg.get("pomodoro")
    p = p if isinstance(p, dict) else {}
    return {"focus": cfg_num(p.get("focus_minutes"), 50, 1, 240), "break": cfg_num(p.get("break_minutes"), 10, 1, 120)}


def daily_goal(cfg):
    return cfg_num(cfg.get("daily_goal_minutes"), 0, 0, 960) * 60


def max_hours(cfg):
    return cfg_num(cfg.get("max_session_hours"), 12, 1, 24)


def desktop_cfg(cfg):
    d = cfg.get("desktop")
    d = d if isinstance(d, dict) else {}
    out = dict(DESKTOP_DEFAULTS)
    for k, v in DESKTOP_DEFAULTS.items():
        if k in d and isinstance(d[k], type(v)):
            out[k] = d[k]
    return out


def clean_schedule_entry(e, profiles=None):
    """Validate one [[schedule]] entry. Returns the public form or raises ValueError."""
    if not isinstance(e, dict):
        raise ValueError("Each scheduled session needs days, a time and a type.")
    days = e.get("days")
    days = [days] if isinstance(days, str) else days
    if not isinstance(days, list) or not days:
        raise ValueError("Pick at least one day.")
    days = [str(d).strip().lower()[:3] for d in days]
    if any(d not in DAYS for d in days):
        raise ValueError("Days must be mon, tue, wed, thu, fri, sat or sun.")
    days = [d for d in DAYS if d in days]
    t = str(e.get("time", "")).strip()
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
        raise ValueError("Time must look like 09:00 (24-hour clock).")
    t = t.zfill(5)
    mode = e.get("mode", "pomodoro")
    if mode not in MODES:
        raise ValueError("Type must be timer, countup or pomodoro.")
    minutes = whole(e.get("minutes", 50))
    if mode == "timer" and not 1 <= minutes <= 720:
        raise ValueError("A timer can be 1 to 720 minutes.")
    if mode == "countup" and not 0 <= minutes <= 720:
        raise ValueError("A count-up minimum can be 0 to 720 minutes.")
    if mode == "pomodoro" and not 1 <= minutes <= 240:
        raise ValueError("Pomodoro blocks can be 1 to 240 minutes.")
    brk = whole(e.get("break", 10)) if mode == "pomodoro" else 0
    if mode == "pomodoro" and not 1 <= brk <= 120:
        raise ValueError("Breaks can be 1 to 120 minutes.")
    profile = str(e.get("profile") or "").strip()
    if profile and profiles is not None and profile not in profiles:
        raise ValueError(f"There's no profile called \"{profile}\".")
    return {"days": days, "time": t, "mode": mode, "minutes": minutes, "break": brk,
            "subject": clean_subject(e.get("subject")), "profile": profile}


def schedule_cfg(cfg):
    """Valid scheduled sessions from the config (bad entries are skipped)."""
    out = []
    raw = cfg.get("schedule")
    for e in raw if isinstance(raw, list) else []:
        try:
            out.append(clean_schedule_entry(e, cfg.get("profiles", {})))
        except ValueError:
            pass
    return out


def describe_entry(e):
    what = {"timer": f"{e['minutes']} min timer",
            "countup": f"count-up (at least {e['minutes']} min)" if e["minutes"] else "count-up",
            "pomodoro": f"pomodoro {e['minutes']}/{e['break']}"}[e["mode"]]
    return f"{e['subject']} {what}" if e.get("subject") else what


def occurrences(entry, around):
    """Datetimes of a scheduled entry on the day before, the day of, and up to 7 days after `around`."""
    hh, mm = map(int, entry["time"].split(":"))
    for i in range(-1, 8):
        d = around.date() + timedelta(days=i)
        if DAYS[d.weekday()] in entry["days"]:
            yield datetime.combine(d, dtime(hh, mm))


def next_scheduled(entries, now=None):
    now = now or datetime.now()
    best = None
    for e in entries:
        for at in occurrences(e, now):
            if at > now and (best is None or at < best[0]):
                best = (at, e)
    if not best:
        return None
    at, e = best
    return {"at": at.timestamp(), "mode": e["mode"], "minutes": e["minutes"], "break": e["break"],
            "subject": e["subject"], "text": describe_entry(e)}


# ---------------------------------------------------------------- password

def load_secret():
    for f in (SYSTEM_SECRET, USER_SECRET):
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return None


def hash_pw(pw, salt_hex):
    return hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1).hex()


def check_pw(secret, pw):
    return hmac.compare_digest(hash_pw(pw, secret["salt"]), secret["hash"])


# ---------------------------------------------------------------- subjects

PALETTE_SIZE = 8


def load_subjects():
    subs = load_json(SUBJECTS_FILE, None)
    if isinstance(subs, list) and subs:
        return subs
    return [{"name": "General", "color": 0}]


def save_subjects(subs):
    write_atomic(SUBJECTS_FILE, json.dumps(subs, indent=1))


def clean_subject(name):
    """One rule for subject names everywhere: trimmed, single spaces, at most 40 chars."""
    return " ".join(str(name or "").split())[:40].strip()


def find_subject(name):
    """The saved spelling of a subject (case-insensitive), or None."""
    name = clean_subject(name).lower()
    return next((s["name"] for s in load_subjects() if s["name"].lower() == name), None)


def edit_subjects(action, name, new_name=None, current=None):
    name = clean_subject(name)
    subs = load_subjects()
    names = [s["name"].lower() for s in subs]
    if not name:
        raise ValueError("Type a subject name.")
    if action == "add":
        if name.lower() in names:
            raise ValueError(f"You already have a subject called {name}.")
        used = {s["color"] for s in subs}
        color = next((i for i in range(PALETTE_SIZE) if i not in used), len(subs) % PALETTE_SIZE)
        subs.append({"name": name, "color": color})
    elif action == "remove":
        if current and current.lower() == name.lower():
            raise ValueError(f"You're studying {current} right now. Switch subject first.")
        subs = [s for s in subs if s["name"].lower() != name.lower()]
        if not subs:
            raise ValueError("Keep at least one subject.")
    elif action == "rename":
        new_name = clean_subject(new_name)
        if not new_name or new_name.lower() in names:
            raise ValueError("Pick a new name that isn't already used.")
        if current and current.lower() == name.lower():
            raise ValueError(f"You're studying {current} right now. Rename it after the session.")
        for s in subs:
            if s["name"].lower() == name.lower():
                s["name"] = new_name
    else:
        raise ValueError("Unknown subject action.")
    save_subjects(subs)
    return subs


# ---------------------------------------------------------------- history + stats

def append_history(entry):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _history_lines():
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        try:
            h = json.loads(line)
        except ValueError:
            continue
        if isinstance(h, dict):
            yield h


def read_history():
    segs, sessions = [], []
    for h in _history_lines():
        try:
            t = h.get("type")
            if t == "seg":
                segs.append((float(h["start"]), float(h["end"]), str(h["subject"])))
            elif t == "session":
                sessions.append(h)
            elif t is None and "start" in h:  # v1 history line
                segs.append((float(h["start"]), float(h["end"]), "Unsorted"))
                sessions.append({"type": "session", "mode": "timer", "start": h["start"], "end": h["end"],
                                 "focus_seconds": h["end"] - h["start"], "subjects": ["Unsorted"],
                                 "blocks": h.get("blocks", 0), "cycles": 1})
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # one bad line shouldn't hide the rest of your history
    return segs, sessions


def session_markers():
    """(the newest session that was opened but never closed, set of closed session ids)"""
    latest, closed = None, set()
    for h in _history_lines():
        if h.get("type") == "open" and isinstance(h.get("session"), dict):
            latest = h
        elif h.get("type") == "session":
            closed.add(h.get("sid"))
    if latest and latest.get("sid") in closed:
        latest = None
    return latest, closed


def split_by_day(segs):
    days = defaultdict(lambda: defaultdict(float))
    for a, b, sub in segs:
        while a < b:
            d = datetime.fromtimestamp(a).date()
            nxt = datetime.combine(d + timedelta(days=1), dtime()).timestamp()
            e = min(b, nxt)
            days[d][sub] += e - a
            a = e
    return days


def week_report(days, sessions, weeks_ago, goal):
    today = date.today()
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks_ago)
    prev = start - timedelta(weeks=1)
    week = [start + timedelta(days=i) for i in range(7)]

    def total(d):
        return sum(days.get(d, {}).values())

    subs = defaultdict(lambda: [0.0, 0.0])
    for i in range(7):
        for s, sec in days.get(start + timedelta(days=i), {}).items():
            subs[s][0] += sec
        for s, sec in days.get(prev + timedelta(days=i), {}).items():
            subs[s][1] += sec
    tot = sum(v[0] for v in subs.values())
    t0 = datetime.combine(start, dtime()).timestamp()
    t1 = datetime.combine(start + timedelta(days=7), dtime()).timestamp()
    in_week = [s for s in sessions if t0 <= float(s.get("start") or 0) < t1]
    counted = [d for d in week if d <= today]
    best = max(week, key=total) if tot else None
    return {
        "weeks_ago": weeks_ago, "start": start.isoformat(), "end": (start + timedelta(days=6)).isoformat(),
        "days": [{"date": d.isoformat(), "total": round(total(d)), "future": d > today,
                  "subjects": {k: round(v) for k, v in days.get(d, {}).items() if v >= 1}} for d in week],
        "total": round(tot), "prev_total": round(sum(v[1] for v in subs.values())),
        "subjects": sorted(({"name": k, "sec": round(a), "prev": round(b)} for k, (a, b) in subs.items() if a >= 30 or b >= 30),
                           key=lambda x: (-x["sec"], -x["prev"])),
        "best_day": {"date": best.isoformat(), "total": round(total(best))} if best else None,
        "sessions": len(in_week), "blocked": sum(int(s.get("blocks") or 0) for s in in_week),
        "goal": goal, "goal_days": sum(1 for d in counted if goal and total(d) >= goal),
        "days_counted": len(counted), "avg": round(tot / max(1, len(counted))),
    }


def compute_stats(live_seg=None, goal=0, weeks_ago=0):
    segs, sessions = read_history()
    if live_seg:
        segs.append(live_seg)
    days = split_by_day(segs)
    today = date.today()
    week_start = today - timedelta(days=today.weekday())

    per_subject = defaultdict(lambda: {"today": 0.0, "week": 0.0, "all": 0.0})
    for d, subs in days.items():
        for s, sec in subs.items():
            per_subject[s]["all"] += sec
            if d >= week_start:
                per_subject[s]["week"] += sec
            if d == today:
                per_subject[s]["today"] += sec

    grid_start = week_start - timedelta(weeks=15)  # Monday, 16 weeks
    heat, d = [], grid_start
    while d <= today:
        heat.append(round(sum(days.get(d, {}).values())))
        d += timedelta(days=1)

    need = goal or STREAK_MIN
    streak, d = 0, today
    if sum(days.get(d, {}).values()) < need:
        d -= timedelta(days=1)  # today isn't over yet
    while sum(days.get(d, {}).values()) >= need:
        streak += 1
        d -= timedelta(days=1)

    return {
        "today": round(sum(days.get(today, {}).values())),
        "goal": goal, "streak": streak, "streak_min": need,
        "subjects": {k: {kk: round(vv) for kk, vv in v.items()} for k, v in per_subject.items()},
        "heat": {"start": grid_start.isoformat(), "days": heat},
        "recent": sessions[-8:][::-1],
        "report": week_report(days, sessions, weeks_ago, goal),
    }


def today_total(live_seg=None):
    segs, _ = read_history()
    if live_seg:
        segs.append(live_seg)
    return sum(split_by_day(segs).get(date.today(), {}).values())


def _cell(v):
    """Stop spreadsheet apps from running a subject name like =HYPERLINK(...) as a formula."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def export_csv(kind):
    segs, sessions = read_history()
    buf = io.StringIO()
    w = csv.writer(buf)
    day = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d")  # noqa: E731
    hhmm = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M")    # noqa: E731
    if kind == "sessions":
        w.writerow(["date", "start", "end", "type", "subjects", "focus_minutes", "blocked_attempts", "pomodoro_blocks"])
        for s in sessions:
            try:
                a, b = float(s["start"]), float(s["end"])
            except (KeyError, TypeError, ValueError):
                continue
            w.writerow([day(a), hhmm(a), hhmm(b), s.get("mode", ""), _cell("; ".join(map(str, s.get("subjects") or []))),
                        round(float(s.get("focus_seconds") or 0) / 60, 1), s.get("blocks", 0),
                        s.get("cycles", 1) if s.get("mode") == "pomodoro" else ""])
    elif kind == "subjects":
        w.writerow(["date", "start", "end", "subject", "minutes"])
        for a, b, sub in segs:
            w.writerow([day(a), hhmm(a), hhmm(b), _cell(sub), round((b - a) / 60, 1)])
    elif kind == "days":
        days = split_by_day(segs)
        totals = defaultdict(float)
        for subs in days.values():
            for k, v in subs.items():
                totals[k] += v
        names = sorted(totals, key=lambda k: -totals[k])
        w.writerow(["date", "total_minutes", *map(_cell, names)])
        for d in sorted(days):
            w.writerow([d.isoformat(), round(sum(days[d].values()) / 60, 1),
                        *[round(days[d].get(n, 0) / 60, 1) for n in names]])
    else:
        raise ValueError("Export sessions, subjects or days.")
    return buf.getvalue()


# ---------------------------------------------------------------- session file protection

def seal_key():
    try:
        k = SEAL_KEY_FILE.read_bytes()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    k = secrets.token_bytes(32)
    SEAL_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEAL_KEY_FILE.write_bytes(k)
    SEAL_KEY_FILE.chmod(0o600)
    return k


def seal(session, key):
    return hmac.new(key, json.dumps(session, sort_keys=True).encode(), "sha256").hexdigest()


_win_clock_fns = None


def _clocks():
    """(wall clock, awake clock, boot clock). The awake clock stops while the laptop is
    suspended and the boot clock doesn't, so together they tell suspend apart from
    someone changing the system clock.
    Linux: CLOCK_MONOTONIC / CLOCK_BOOTTIME. Windows: QueryUnbiasedInterruptTime / GetTickCount64."""
    global _win_clock_fns
    if WINDOWS:
        import ctypes
        if _win_clock_fns is None:
            k32 = ctypes.WinDLL("kernel32")
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            k32.QueryUnbiasedInterruptTime.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
            _win_clock_fns = k32
        awake = ctypes.c_ulonglong()
        _win_clock_fns.QueryUnbiasedInterruptTime(ctypes.byref(awake))  # 100 ns units, stops in sleep
        return time.time(), awake.value / 1e7, _win_clock_fns.GetTickCount64() / 1000
    boot = time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic()
    return time.time(), time.monotonic(), boot


# ---------------------------------------------------------------- session

SESSION_KEYS = ("id", "mode", "profile", "rules", "started", "phase", "phase_started", "target",
                "subject", "seg_start", "subjects", "focus_seconds", "blocks", "pomo")


def upgrade_session(s):
    """Accept a session file from lockin v1 (a plain countdown) so updating
    mid-session resumes it as a timer instead of crashing the daemon."""
    if "mode" not in s and "ends_at" in s:
        s = {"id": secrets.token_hex(6), "mode": "timer", "profile": s.get("profile", "general"),
             "rules": s["rules"], "secret": s.get("secret"), "started": s["started"],
             "phase": "focus", "phase_started": s["started"],
             "target": max(0, s["ends_at"] - s["started"]), "subject": "Unsorted",
             "seg_start": s["started"], "subjects": ["Unsorted"], "focus_seconds": 0.0,
             "blocks": s.get("blocks", 0), "reached_note": False, "pomo": None}
    missing = [k for k in SESSION_KEYS if k not in s]
    if missing:
        raise KeyError(f"session file is missing {', '.join(missing)}")
    return s


class State:
    """session dict:
      mode: timer | countup | pomodoro      phase: focus | break
      phase_started, target (min seconds for this focus block), subject, seg_start
      pomo: {focus, break, cycle, break_ends, next_focus}
      max_hours (frozen), last_seen (for downtime)
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.session = None
        self.heartbeats = {}
        self.rev = 0
        self.notice = None
        self._wall, self._mono, self._boot = _clocks()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.key = seal_key()
        try:
            self.session, self.notice = self._load()
        except Exception as e:  # never let a weird file stop the daemon from starting
            print(f"couldn't load the session: {e!r}", file=sys.stderr)
        if self.session:
            self._downtime(self._wall)
            self._save()

    # -- persistence
    def _load(self):
        """Resume after a kill/reboot. The session is stored twice (state dir + data dir),
        each sealed with an HMAC, and the history has an "open" line for every session.
        - one copy missing or edited: use the other one
        - both gone or edited while history says a session is open: rebuild it from the
          history line and restart the current block from zero (editing files costs time)"""
        found = []  # (session, rev, sealed_ok)
        for f in (SESSION_FILE, SESSION_COPY):
            try:
                blob = json.loads(f.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                found.append((None, -1, False))
                continue
            if isinstance(blob, dict) and isinstance(blob.get("session"), dict) and "seal" in blob:
                ok = hmac.compare_digest(str(blob["seal"]), seal(blob["session"], self.key))
                found.append((blob["session"], int(blob.get("rev") or 0), ok))
            elif isinstance(blob, dict):
                found.append((blob, -1, None))  # plain file from lockin 2.0 or v1
            else:
                found.append((None, -1, False))
        pending, closed = session_markers()

        for sess, rev, ok in sorted((x for x in found if x[2] is True), key=lambda x: -x[1]):
            if sess.get("id") in closed:
                continue  # that session already ended; a leftover file
            try:
                sess = upgrade_session(sess)
            except (KeyError, TypeError, ValueError):
                continue
            self.rev = rev
            if len(found) < 2 or any(x[2] is not True for x in found):
                return sess, "One copy of the session file was missing or edited, so lockin used its backup copy."
            return sess, None

        if pending:
            s = dict(pending["session"])
            now = time.time()
            s.update(phase="focus", phase_started=now, seg_start=now, last_seen=now, focus_seconds=0.0,
                     blocks=0, reached_note=not s.get("target"))
            if s.get("pomo"):
                s["pomo"] = dict(s["pomo"], break_ends=None, warned=False)
            try:
                s = upgrade_session(s)
            except (KeyError, TypeError, ValueError):
                return None, None
            msg = "The session files were deleted or edited, so lockin restored the session and restarted this block from zero."
            notify(msg, key="restored", urgent=True)
            return s, msg

        for sess, _rev, ok in found:
            if ok is None and sess:
                try:
                    s = upgrade_session(sess)
                except (KeyError, TypeError, ValueError) as e:
                    print(f"ignoring bad session file: {e!r}", file=sys.stderr)
                    continue
                if s.get("id") not in closed:
                    return s, None
        return None, None

    def _save(self):
        if self.session is None:
            for f in (SESSION_FILE, SESSION_COPY):
                f.unlink(missing_ok=True)
            return
        self.rev += 1
        blob = json.dumps({"v": 2, "rev": self.rev, "seal": seal(self.session, self.key), "session": self.session})
        for f in (SESSION_FILE, SESSION_COPY):
            try:
                write_atomic(f, blob)
            except OSError as e:
                print(f"couldn't write {f}: {e}", file=sys.stderr)

    def _close_seg(self, now):
        s = self.session
        if s and s.get("seg_start"):
            if now - s["seg_start"] >= 5:
                append_history({"type": "seg", "sid": s["id"], "subject": s["subject"],
                                "start": s["seg_start"], "end": now})
                s["focus_seconds"] += now - s["seg_start"]
                if s["subject"] not in s["subjects"]:
                    s["subjects"].append(s["subject"])
            s["seg_start"] = None

    def _end(self, now):
        s = self.session
        self._close_seg(now)
        append_history({"type": "session", "sid": s["id"], "mode": s["mode"], "start": s["started"],
                        "end": now, "focus_seconds": round(s["focus_seconds"]),
                        "subjects": s["subjects"], "blocks": s["blocks"],
                        "cycles": (s.get("pomo") or {}).get("cycle", 1)})
        self.session = None
        self.notice = None
        self._save()

    # -- time
    def _shift(self, d):
        """Move the whole session timeline by d seconds (used when the wall clock jumps)."""
        s = self.session
        for k in ("started", "phase_started", "seg_start", "last_seen"):
            if s.get(k):
                s[k] += d
        if s.get("pomo") and s["pomo"].get("break_ends"):
            s["pomo"]["break_ends"] += d

    def _pause(self, gap_start, now):
        """Asleep or not running from gap_start to now: that time doesn't count toward
        the minimum and isn't logged as study time. (Breaks keep running.)"""
        s = self.session
        s["last_seen"] = now
        if s["phase"] != "focus":
            return
        if s.get("seg_start") and gap_start > s["seg_start"]:
            self._close_seg(gap_start)
        s["seg_start"] = now
        s["phase_started"] += now - max(gap_start, s["phase_started"])
        if now - gap_start >= 300:
            notify(f"Welcome back. The {human(now - gap_start)} away doesn't count toward your minimum.", key="away")

    def _downtime(self, now):
        s = self.session
        last = s.get("last_seen")
        if last is None:
            return
        if now < last:
            self._shift(now - last)  # clock went backwards while lockin was off
        elif now - last > GAP:
            self._pause(last, now)

    def _sync(self):
        """Call with the lock held, before using the time. Returns the current wall time."""
        wall, mono, boot = _clocks()
        slept = (boot - self._boot) - (mono - self._mono)
        jump = (wall - self._wall) - (boot - self._boot)
        self._wall, self._mono, self._boot = wall, mono, boot
        s = self.session
        if s:
            if abs(jump) > 0.5:
                self._shift(jump)  # someone changed the clock: the session moves with it
            if slept > 2:
                self._pause(wall - slept, wall)
            if abs(jump) > 0.5 or slept > 2:
                self._save()
        return wall

    # -- helpers
    def _reached(self, now):
        s = self.session
        return s["phase"] == "focus" and now - s["phase_started"] >= s["target"]

    def _authorise(self, given):
        secret = self.session.get("secret")
        if secret:
            if not given or not check_pw(secret, str(given)):
                raise PermissionError("That password isn't right.")
        elif str(given or "").strip().lower() != STOP_PHRASE:
            raise PermissionError(f'Type exactly: "{STOP_PHRASE}"')

    def _need(self):
        if not self.session:
            raise ValueError("No session is running.")

    def live_seg(self):
        with self.lock:
            s = self.session
            return (s["seg_start"], self._sync(), s["subject"]) if s and s.get("seg_start") else None

    # -- actions
    def start(self, mode, subject, profile, minutes=0, focus=None, brk=None, why=""):
        cfg = load_config()
        with self.lock:
            if self.session:
                raise ValueError("A session is already running.")
            if mode not in MODES:
                raise ValueError("Pick timer, count up or pomodoro.")
            d = pomo_defaults(cfg)
            if mode == "pomodoro":
                focus, brk = whole(focus, "Focus") or d["focus"], whole(brk, "Break") or d["break"]
                if not (1 <= focus <= 240 and 1 <= brk <= 120):
                    raise ValueError("Focus blocks can be 1 to 240 minutes and breaks 1 to 120 minutes.")
                minutes = focus
            minutes = whole(minutes)
            if mode == "timer" and not 1 <= minutes <= 720:
                raise ValueError("A timer can be 1 to 720 minutes.")
            if not 0 <= minutes <= 720:
                raise ValueError("The minimum can be 0 to 720 minutes.")
            rules = build_rules(cfg, profile)
            # only touch the subject list once everything else is valid
            subject = clean_subject(subject)
            if not subject:
                subject = load_subjects()[0]["name"]
            elif not find_subject(subject):
                edit_subjects("add", subject)
            subject = find_subject(subject) or subject
            now = self._sync()
            self.session = {
                "id": secrets.token_hex(6), "mode": mode, "profile": profile,
                "rules": rules, "secret": load_secret(), "max_hours": max_hours(cfg),
                "started": now, "phase": "focus", "phase_started": now, "target": minutes * 60,
                "subject": subject, "seg_start": now, "subjects": [subject],
                "focus_seconds": 0.0, "blocks": 0, "reached_note": minutes == 0, "last_seen": now,
                "pomo": {"focus": focus, "break": brk, "cycle": 1, "break_ends": None,
                         "next_focus": focus, "warned": False} if mode == "pomodoro" else None,
            }
            self.notice = None
            self.heartbeats.clear()
            append_history({"type": "open", "sid": self.session["id"], "at": now, "session": self.session})
            self._save()
            try:
                write_atomic(LAST_FILE, json.dumps({"mode": mode, "minutes": minutes, "focus": focus, "break": brk,
                                                    "subject": subject, "profile": profile}))
            except OSError:
                pass
        what = {"timer": f"{minutes} min timer", "countup": "count-up",
                "pomodoro": f"pomodoro {focus}/{brk}"}[mode]
        notify(f"{why}Locked in: {subject}, {what}.")

    def set_target(self, minutes, given=None):
        with self.lock:
            self._need()
            now = self._sync()
            s = self.session
            if s["phase"] != "focus":
                raise ValueError("You're on a break. Change this once the next block starts.")
            new = whole(minutes) * 60
            if not 0 <= new <= 720 * 60:
                raise ValueError("The minimum can be 0 to 720 minutes.")
            if new < s["target"]:
                self._authorise(given)  # lowering the bar needs the password
            s["target"] = new
            s["reached_note"] = now - s["phase_started"] >= new
            self._save()

    def extend(self, minutes):
        with self.lock:
            self._need()
            now = self._sync()
            s = self.session
            if s["phase"] != "focus":
                raise ValueError("You're on a break. Add time once the next block starts.")
            minutes = whole(minutes)
            if not 1 <= minutes <= 240:
                raise ValueError("You can add 1 to 240 minutes at a time.")
            # extending after the minimum: new minimum = time so far + minutes
            base = max(s["target"], now - s["phase_started"])
            s["target"] = base + minutes * 60
            s["reached_note"] = False
            self._save()

    def switch_subject(self, subject):
        subject = clean_subject(subject)
        if not subject:
            raise ValueError("Pick a subject.")
        self._need()
        if not find_subject(subject):
            edit_subjects("add", subject)
        subject = find_subject(subject) or subject
        with self.lock:
            self._need()
            if self.session["subject"] == subject:
                return  # already on it; don't split the time into a new segment
            now = self._sync()
            self._close_seg(now)
            self.session["subject"] = subject
            if self.session["phase"] == "focus":
                self.session["seg_start"] = now
            self._save()

    def start_break(self, brk, next_focus, given=None):
        with self.lock:
            self._need()
            now = self._sync()
            s = self.session
            if s["mode"] != "pomodoro":
                raise ValueError("Breaks are only for pomodoro sessions.")
            if s["phase"] != "focus":
                raise ValueError("You're already on a break.")
            brk, next_focus = whole(brk, "Break"), whole(next_focus, "Next block")
            if not (1 <= brk <= 120 and 1 <= next_focus <= 240):
                raise ValueError("Breaks can be 1 to 120 minutes and focus blocks 1 to 240 minutes.")
            if not self._reached(now):
                self._authorise(given)
            self._close_seg(now)
            s["phase"], s["phase_started"] = "break", now
            s["pomo"].update(break_ends=now + brk * 60, next_focus=next_focus, warned=False,
                             **{"break": brk, "focus": next_focus})
            self._save()
        notify(f"Break: {brk} min. Focus block starts by itself after.")

    def skip_break(self):
        with self.lock:
            self._need()
            now = self._sync()
            if self.session["phase"] != "break":
                raise ValueError("You're not on a break.")
            self._begin_focus(now)

    def _begin_focus(self, now):
        s = self.session
        p = s["pomo"]
        s["phase"], s["phase_started"], s["seg_start"] = "focus", now, now
        s["target"], s["reached_note"] = p["next_focus"] * 60, False
        s["last_seen"] = now
        p["cycle"] += 1
        p["break_ends"] = None
        self.heartbeats.clear()
        self._save()
        notify(f"Break over. Focus block {p['cycle']}: {p['next_focus']} min of {s['subject']}.",
               key=f"focus-{p['cycle']}", urgent=True, sound=True)

    def stop(self, given=None):
        with self.lock:
            self._need()
            now = self._sync()
            if not self._reached(now):
                self._authorise(given)
            self._end(now)
        notify("Session saved. Apps unlocked.")

    def tick(self):
        with self.lock:
            now = self._sync()
            s = self.session
            if not s:
                return
            if now - s.get("last_seen", 0) >= 30:
                s["last_seen"] = now
                self._save()
            limit = s.get("max_hours", 12)  # frozen at start, so lowering it mid-session does nothing
            if now - s["phase_started"] > limit * 3600:  # forgot to stop
                self._end(s["phase_started"] + limit * 3600)
                notify(f"Session auto-stopped after {limit} h.")
                return
            if s["phase"] == "focus" and not s["reached_note"] and self._reached(now):
                s["reached_note"] = True
                self._save()
                if s["mode"] == "pomodoro":
                    notify("Study time has ended. Start your break when you're ready - the clock keeps counting.",
                           key="reached", urgent=True, sound=True)
                else:
                    notify("Minimum done. Still locked and counting up - stop whenever you're ready.",
                           key="reached", urgent=True, sound=True)
            if s["phase"] == "break":
                p = s["pomo"]
                if not p["warned"] and p["break_ends"] - now <= 60:
                    p["warned"] = True
                    notify("1 minute of break left.", key="warn")
                if now >= p["break_ends"]:
                    self._begin_focus(now)

    def add_block(self):
        with self.lock:
            if self.session:
                self.session["blocks"] += 1
                self._save()

    def heartbeat(self, browser):
        self.heartbeats[browser] = time.time()

    def last_heartbeat(self):
        s = self.session
        return max([DAEMON_STARTED, s["phase_started"] if s else 0, *self.heartbeats.values()])

    def locked(self):
        s = self.session
        return bool(s and s["phase"] == "focus")

    # -- status
    def status(self, lite=False):
        # The lite status (extension + heartbeat) never reads config.toml, so a typo
        # in the config can't make the browser think the daemon is gone.
        with self.lock:
            now = self._sync()
            s = self.session
            out = {"now": now, "locked": self.locked(), "stop_phrase": STOP_PHRASE}
            if s:
                pub = {k: s[k] for k in ("id", "mode", "profile", "started", "phase", "phase_started",
                                         "target", "subject", "blocks", "pomo", "subjects")}
                pub["reached"] = self._reached(now)
                pub["needs_password"] = bool(s.get("secret"))
                pub["focus_seconds"] = s["focus_seconds"] + (now - s["seg_start"] if s.get("seg_start") else 0)
                out["session"] = pub
                out["rules"] = s["rules"]
                if s["phase"] == "focus":
                    out["lock_from"], out["lock_until"] = 0, s["phase_started"] + s["target"]
                else:
                    p = s["pomo"]
                    out["lock_from"] = p["break_ends"]
                    out["lock_until"] = p["break_ends"] + p["next_focus"] * 60
            else:
                out["session"] = None
            live = (s["seg_start"], now, s["subject"]) if s and s.get("seg_start") else None
        if lite:
            return out
        cfg, err = load_config_or_defaults()
        goal = daily_goal(cfg)
        out["config_error"] = err
        out["notice"] = self.notice
        out["subjects"] = load_subjects()
        out["profiles"] = {n: (p.get("description", "") if isinstance(p, dict) else "")
                           for n, p in (cfg.get("profiles") or {}).items()}
        out["default_profile"] = cfg.get("default_profile", "general")
        out["pomodoro"] = pomo_defaults(cfg)
        out["password_set"] = bool(load_secret())
        out["goal"] = goal
        out["desktop"] = desktop_cfg(cfg)
        out["platform"] = PLATFORM
        out["next_scheduled"] = next_scheduled(schedule_cfg(cfg))
        out["last"] = load_json(LAST_FILE, None)
        out["stats"] = compute_stats(live, goal)
        return out


# ---------------------------------------------------------------- settings page

class SettingsLocked(Exception):
    pass


class SettingsInvalid(ValueError):
    def __init__(self, fields):
        super().__init__("Some settings need fixing.")
        self.fields = fields


PROFILE_KEYS = ("youtube", "youtube_search", "youtube_channels", "youtube_playlists", "youtube_videos")
# Never let a blocklist pattern hit something the desktop needs to keep running.
CRITICAL_APPS = ["hyprland", "xwayland", "systemd", "dbus-daemon", "dbus-broker", "python", "python3",
                 "sh", "bash", "fish", "zsh", "sudo", "login", "sddm", "gdm", "greetd", "pipewire",
                 "pipewire-pulse", "wireplumber", "waybar", "hyprpaper", "hypridle", "hyprlock",
                 "xdg-desktop-portal", "xdg-desktop-portal-hyprland", "polkit-gnome-authentication-agent-1",
                 "kitty", "foot", "alacritty", "wezterm-gui", "mako", "dunst", "swaync", "networkmanager",
                 "lockin", "lockin.py", "pacman"]
CRITICAL_WINDOWS = ["kitty", "foot", "alacritty", "org.wezfurlong.wezterm", "waybar", "hyprland",
                    "xdg-desktop-portal-gtk", "org.kde.polkit-kde-authentication-agent-1"]
# Windows: never closed or killed, whatever the config says (checked again at runtime).
WIN_PROTECTED = {
    "system", "registry", "smss", "csrss", "wininit", "winlogon", "services", "lsass", "svchost", "fontdrvhost",
    "dwm", "explorer", "sihost", "ctfmon", "taskhostw", "runtimebroker", "dllhost", "userinit", "logonui",
    "lockapp", "consent", "audiodg", "spoolsv", "wudfhost", "searchhost", "searchapp", "searchui",
    "startmenuexperiencehost", "shellexperiencehost", "textinputhost", "applicationframehost",
    "securityhealthsystray", "securityhealthservice", "msmpeng", "conhost", "openconsole", "windowsterminal",
    "cmd", "powershell", "pwsh", "python", "pythonw", "py", "pyw", "lockin",
}


def win_names(path):
    """'C:\\Games\\Steam\\steam.exe' -> ('steam', 'steam.exe', 'c:/games/steam/steam.exe')"""
    full = str(path).lower().replace("\\", "/")
    name = full.rsplit("/", 1)[-1]
    return (name[:-4] if name.endswith(".exe") else name), name, full


def win_matches(path, patterns):
    """Windows: a pattern can be a program name (steam, steam.exe) or a folder (*/steamapps/common/*)."""
    names = win_names(path)
    return any(fnmatch.fnmatchcase(n, p.lower().replace("\\", "/")) for p in patterns for n in names)


def editable_values(cfg):
    """The settings the website can change, in one plain shape, with defaults filled in."""
    pomo = pomo_defaults(cfg)
    a = cfg.get("always") if isinstance(cfg.get("always"), dict) else {}
    profiles = {}
    for name, p in (cfg.get("profiles") or {}).items():
        if not isinstance(p, dict):
            continue
        profiles[name] = {
            "description": str(p.get("description", "")),
            "youtube": p.get("youtube") if p.get("youtube") in YOUTUBE_MODES else "clean",
            "youtube_search": bool(p.get("youtube_search", True)),
            "youtube_channels": str_list(p.get("youtube_channels")),
            "youtube_playlists": str_list(p.get("youtube_playlists")),
            "youtube_videos": str_list(p.get("youtube_videos")),
        }
    return {
        "daily_goal_minutes": daily_goal(cfg) // 60,
        "pomodoro": {"focus_minutes": pomo["focus"], "break_minutes": pomo["break"]},
        "default_profile": str(cfg.get("default_profile", "general")),
        "max_session_hours": max_hours(cfg),
        "weekly_notification": bool(cfg.get("weekly_notification", True)),
        "always": {k: str_list(a.get(k)) for k in ("allow_sites", "blocked_apps", "blocked_windows")},
        "profiles": profiles,
        "desktop": desktop_cfg(cfg),
        "schedule": schedule_cfg(cfg),
    }


def leaves(v):
    out = {(k,): v[k] for k in ("daily_goal_minutes", "default_profile", "max_session_hours",
                                "weekly_notification", "schedule")}
    for k in ("focus_minutes", "break_minutes"):
        out[("pomodoro", k)] = v["pomodoro"][k]
    for k in ("allow_sites", "blocked_apps", "blocked_windows"):
        out[("always", k)] = v["always"][k]
    for p, pv in v["profiles"].items():
        for k in PROFILE_KEYS:
            out[("profiles", p, k)] = pv[k]
    for k in DESKTOP_DEFAULTS:
        out[("desktop", k)] = v["desktop"][k]
    return out


def _host_from(text):
    x = text.strip().lower()
    if "://" in x:
        x = urllib.parse.urlsplit(x).hostname or ""
    x = x.split("/")[0].split("?")[0].split(":")[0].strip(".")
    return x[4:] if x.startswith("www.") else x


def _youtube_id(text, kind):
    x = text.strip()
    if "youtu" in x and "/" in x:
        u = urllib.parse.urlsplit(x if "://" in x else "https://" + x)
        q = urllib.parse.parse_qs(u.query)
        if kind == "playlist":
            return (q.get("list") or [""])[0]
        if kind == "video":
            if q.get("v"):
                return q["v"][0]
            parts = [p for p in u.path.split("/") if p]
            if u.hostname and u.hostname.endswith("youtu.be") and parts:
                return parts[0]
            return parts[1] if len(parts) > 1 and parts[0] in ("live", "shorts", "embed") else ""
        if kind == "channel":
            parts = [p for p in u.path.split("/") if p]
            if parts and parts[0].startswith("@"):
                return urllib.parse.unquote(parts[0])
            if len(parts) > 1 and parts[0] == "channel":
                return parts[1]
            return ""
    return x


def _norm_channel(text):
    x = _youtube_id(text, "channel")
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", x):
        return x.lower()
    x = x.lower()
    return x if x.startswith("@") else "@" + x


CHECKS = {
    "site": (_host_from, lambda x: re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", x),
             "isn't a website address like example.com"),
    "app": (lambda x: x.strip().lower(), lambda x: re.fullmatch(r"[a-z0-9._+\-*?\[\]]{1,80}", x),
            "isn't a process name (letters, numbers, . _ - and * wildcards)"),
    "window": (lambda x: x.strip().lower(), lambda x: re.fullmatch(r"[a-z0-9._+\-*?\[\]]{1,120}", x),
               "isn't a window class (see hyprctl clients)"),
}
if WINDOWS:  # program names or folders, e.g. steam, discord.exe, */steamapps/common/*
    _win_pattern = (lambda x: x.strip().lower().replace("\\", "/"), lambda x: re.fullmatch(r"[a-z0-9._+\-*?\[\]/ ()&':~]{1,200}", x))
    CHECKS = {**CHECKS, "app": (*_win_pattern, "isn't a program name, like steam or discord.exe"),
              "window": (*_win_pattern, "isn't a program name or folder, like steam or */steamapps/common/*")}
CHECKS = {
    **CHECKS,
    "channel": (_norm_channel, lambda x: re.fullmatch(r"@[\w.\-·]{3,100}|uc[a-z0-9_-]{22}", x),
                "isn't a channel @handle or channel ID"),
    "playlist": (lambda x: _youtube_id(x, "playlist"), lambda x: re.fullmatch(r"[A-Za-z0-9_-]{10,64}", x),
                 "isn't a playlist ID (the list=... part of the URL)"),
    "video": (lambda x: _youtube_id(x, "video"), lambda x: re.fullmatch(r"[A-Za-z0-9_-]{11}", x),
              "isn't a video ID (the v=... part of the URL)"),
}


def _critical_hits(pattern, kind):
    if WINDOWS:
        return [c for c in sorted(WIN_PROTECTED)
                if win_matches(f"c:/windows/system32/{c}.exe", [pattern]) or win_matches(f"c:/windows/{c}.exe", [pattern])]
    return [c for c in (CRITICAL_APPS if kind == "app" else CRITICAL_WINDOWS) if fnmatch.fnmatch(c, pattern)]


def clean_list(value, kind):
    if not isinstance(value, list):
        raise ValueError("Send a list.")
    if len(value) > 300:
        raise ValueError("That's more than 300 entries.")
    norm, ok, msg = CHECKS[kind]
    out = []
    for raw in value:
        if not isinstance(raw, str) or not raw.strip():
            continue
        x = norm(raw)
        if not ok(x):
            raise ValueError(f"“{raw.strip()[:80]}” {msg}.")
        if kind in ("app", "window"):
            if not x.strip("*?[]"):
                raise ValueError(f"“{raw.strip()}” would match everything.")
            hits = _critical_hits(x, kind)
            if hits:
                raise ValueError(f"“{raw.strip()}” would also close {', '.join(hits[:3])}, which your desktop needs.")
        if x not in out:
            out.append(x)
    return out


def parse_combo(text):
    """'SUPER ALT, L' -> (modmask, 'L', 'SUPER ALT, L'). Raises ValueError."""
    mods_map = {"SHIFT": 1, "CTRL": 4, "CONTROL": 4, "ALT": 8, "SUPER": 64, "WIN": 64, "LOGO": 64, "MOD4": 64}
    m = re.fullmatch(r"\s*([A-Za-z0-9_ ]*?)\s*,\s*([A-Za-z0-9_]{1,24})\s*", str(text))
    if not m:
        raise ValueError("Write a shortcut like SUPER ALT, L")
    mods = m.group(1).upper().replace("_", " ").split()
    if any(x not in mods_map for x in mods):
        raise ValueError("Modifiers can be SUPER, ALT, CTRL and SHIFT.")
    if not mods:
        raise ValueError("Use at least one modifier, like SUPER.")
    mask = 0
    for x in mods:
        mask |= mods_map[x]
    canon = []
    for name, bit in (("SUPER", 64), ("CTRL", 4), ("ALT", 8), ("SHIFT", 1)):
        if mask & bit:
            canon.append(name)
    key = m.group(2)
    key = key.upper() if len(key) == 1 else key
    return mask, key, f"{' '.join(canon)}, {key}"


def validate_settings(v, cfg):
    """Check everything the Settings page sends. Returns the clean values or raises SettingsInvalid."""
    if not isinstance(v, dict):
        raise SettingsInvalid({"": "Send the settings as an object."})
    cur = editable_values(cfg)
    profiles = list(cur["profiles"])
    errors, out = {}, {}

    def num(path, value, lo, hi, what, unit="minutes"):
        try:
            n = whole(value, what)
            if not lo <= n <= hi:
                raise ValueError(f"{what} can be {lo} to {hi} {unit}.")
            return n
        except ValueError as e:
            errors[path] = str(e)

    def get(d, *keys):
        for k in keys:
            d = d.get(k) if isinstance(d, dict) else None
        return d

    out["daily_goal_minutes"] = num("daily_goal_minutes", v.get("daily_goal_minutes"), 0, 960, "The daily goal")
    out["pomodoro"] = {"focus_minutes": num("pomodoro.focus_minutes", get(v, "pomodoro", "focus_minutes"), 1, 240, "Focus blocks"),
                       "break_minutes": num("pomodoro.break_minutes", get(v, "pomodoro", "break_minutes"), 1, 120, "Breaks")}
    out["max_session_hours"] = num("max_session_hours", v.get("max_session_hours"), 1, 24, "The longest session", "hours")
    dp = v.get("default_profile")
    if dp not in profiles:
        errors["default_profile"] = "Pick one of your profiles."
    out["default_profile"] = dp
    out["weekly_notification"] = bool(v.get("weekly_notification"))

    out["always"] = {}
    for key, kind in (("allow_sites", "site"), ("blocked_apps", "app"), ("blocked_windows", "window")):
        try:
            out["always"][key] = clean_list(get(v, "always", key), kind)
        except ValueError as e:
            errors[f"always.{key}"] = str(e)

    out["profiles"] = {}
    sent = v.get("profiles") if isinstance(v.get("profiles"), dict) else {}
    for name in profiles:
        p, q = sent.get(name) if isinstance(sent.get(name), dict) else {}, {}
        q["description"] = cur["profiles"][name]["description"]
        if p.get("youtube") not in YOUTUBE_MODES:
            errors[f"profiles.{name}.youtube"] = "Pick clean, whitelist or off."
        q["youtube"] = p.get("youtube")
        q["youtube_search"] = bool(p.get("youtube_search"))
        for key, kind in (("youtube_channels", "channel"), ("youtube_playlists", "playlist"), ("youtube_videos", "video")):
            try:
                q[key] = clean_list(p.get(key), kind)
            except ValueError as e:
                errors[f"profiles.{name}.{key}"] = str(e)
        out["profiles"][name] = q

    d = v.get("desktop") if isinstance(v.get("desktop"), dict) else {}
    out["desktop"] = {"waybar": bool(d.get("waybar")), "keybinds": bool(d.get("keybinds"))}
    combos = {}
    for k in KEY_ACTIONS:
        try:
            mask, key, canon = parse_combo(d.get(k, ""))
            if (mask, key) in combos:
                raise ValueError("Two actions can't share a shortcut.")
            if WINDOWS:
                win_hotkey(canon)  # letters, numbers and F-keys only
            combos[(mask, key)] = k
            out["desktop"][k] = canon
        except ValueError as e:
            errors[f"desktop.{k}"] = str(e)

    sched = v.get("schedule")
    out["schedule"] = []
    if not isinstance(sched, list) or len(sched) > 30:
        errors["schedule"] = "Up to 30 scheduled sessions."
    else:
        for i, e in enumerate(sched):
            try:
                out["schedule"].append(clean_schedule_entry(e, profiles))
            except ValueError as err:
                errors[f"schedule.{i}"] = str(err)
    if errors:
        raise SettingsInvalid(errors)
    return out


def settings_view(state):
    try:
        toml = _read_toml()
        toml_err = None
    except ConfigError as e:
        toml, toml_err = {}, str(e)
    cfg, err = load_config_or_defaults()
    eff, base = editable_values(cfg), editable_values(toml)
    lb = leaves(base)
    changed = sorted(".".join(p) for p, val in leaves(eff).items() if lb.get(p) != val)
    running = state.session is not None
    return {
        "locked": running,
        "locked_reason": "A session is running (breaks count too). Settings unlock when it ends, so they can't be used to get out early." if running else None,
        "values": eff, "changed": changed, "config_error": err or toml_err,
        "files": {"config": str(CONFIG_FILE), "settings": str(SETTINGS_FILE), "backups": str(BACKUP_DIR)},
        "subjects": [s["name"] for s in load_subjects()],
        "command": (str(DATA_DIR / "bin/lockin.cmd") if WINDOWS else
                    str(HOME / ".local/bin/lockin") if (HOME / ".local/bin/lockin").exists() else str(SELF)),
        "password_set": bool(load_secret()),
        "platform": PLATFORM, "restart_hint": RESTART_HINT,
    }


def backup_config():
    """Copy the current config.toml and settings.json into backups/ before a save (keeps the last 30)."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    for src, name in ((CONFIG_FILE, f"config-{stamp}.toml"), (SETTINGS_FILE, f"settings-{stamp}.json")):
        if src.exists():
            shutil.copy2(src, BACKUP_DIR / name)
    for pattern in ("config-*.toml", "settings-*.json"):
        for old in sorted(BACKUP_DIR.glob(pattern))[:-30]:
            old.unlink(missing_ok=True)


def save_settings(state, values, jobs=None):
    with state.lock:  # held for the whole save so a session can't start halfway through
        if state.session:
            raise SettingsLocked("Settings are read-only while a session is running.")
        cfg, _ = load_config_or_defaults()
        clean = validate_settings(values, cfg)
        try:
            base = leaves(editable_values(_read_toml()))
        except ConfigError:
            base = {}
        over = {}
        for path, val in leaves(clean).items():
            if base.get(path) != val:  # only store what differs from config.toml
                d = over
                for k in path[:-1]:
                    d = d.setdefault(k, {})
                d[path[-1]] = val
        backup_config()
        if over:
            write_atomic(SETTINGS_FILE, json.dumps(over, indent=2) + "\n")
        else:
            SETTINGS_FILE.unlink(missing_ok=True)
    if jobs:
        jobs.skip_past(clean["schedule"])
    return settings_view(state)


def reset_settings(state):
    with state.lock:
        if state.session:
            raise SettingsLocked("Settings are read-only while a session is running.")
        backup_config()
        SETTINGS_FILE.unlink(missing_ok=True)
    return settings_view(state)


# ---------------------------------------------------------------- desktop enforcement

_last_note = {}


def notify(msg, key=None, urgent=False, sound=False):
    key = key or msg
    if time.time() - _last_note.get(key, 0) < 20:
        return
    _last_note[key] = time.time()
    if WINDOWS:
        try:
            _win_toast(msg, urgent)  # Windows plays its own notification sound
        except OSError:
            pass
        return
    args = ["notify-send", "-a", "lockin"] + (["-u", "critical"] if urgent else []) + ["lockin", msg]
    try:
        subprocess.run(args, timeout=3)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        env = hypr_env()
        if env:
            subprocess.run(["hyprctl", "notify", "1", "8000", "0", f"lockin: {msg}"],
                           env=env, capture_output=True, timeout=3)
    if sound:
        bell = "/usr/share/sounds/freedesktop/stereo/complete.oga"
        if Path(bell).exists():
            try:
                subprocess.Popen(["pw-play", bell], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                pass


def hypr_env():
    env = os.environ.copy()
    rt = Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    sig = env.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig or not (rt / "hypr" / sig / ".socket.sock").exists():
        socks = sorted((rt / "hypr").glob("*/.socket.sock"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if not socks:
            return None
        sig = socks[0].parent.name
    env["HYPRLAND_INSTANCE_SIGNATURE"] = sig
    return env


def hypr(env, *args):
    try:
        return subprocess.run(["hyprctl", *args], env=env, capture_output=True, text=True, timeout=3).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def matches(name, patterns):
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def kill_processes(patterns):
    if not patterns:
        return
    me, uid = os.getpid(), os.getuid()
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == me:
            continue
        try:
            if d.stat().st_uid != uid:
                continue
            comm = (d / "comm").read_text(encoding="utf-8").strip().lower()
            argv0 = (d / "cmdline").read_bytes().split(b"\0")[0].decode(errors="ignore")
            exe = os.path.basename(argv0).lower()
        except OSError:
            continue
        if matches(comm, patterns) or (exe and matches(exe, patterns)):
            try:
                os.kill(int(d.name), signal.SIGTERM)
                notify(f"Closed {comm}. Not now.", key=f"kill-{comm}")
            except OSError:
                pass


_close_attempts = {}


def enforce_windows(state, rules):
    env = hypr_env()
    if not env:
        return False
    try:
        clients = json.loads(hypr(env, "-j", "clients") or "[]")
    except ValueError:
        return False
    browser_stale = time.time() - state.last_heartbeat() > HEARTBEAT_GRACE
    seen = set()
    for c in clients:
        cls = (c.get("class") or c.get("initialClass") or "").lower()
        addr = c.get("address")
        if not cls or not addr:
            continue
        is_browser = matches(cls, rules["browser_classes"])
        reason = None
        if matches(cls, rules["blocked_windows"]):
            reason = f"{cls} is blocked while you study"
        elif is_browser and browser_stale:
            reason = "Browser closed: the lockin extension isn't running in it"
        elif rules["allowed_windows"] and not is_browser and not matches(cls, rules["allowed_windows"]):
            reason = f"{cls} isn't on this profile's app list"
        if not reason:
            continue
        seen.add(addr)
        n = _close_attempts[addr] = _close_attempts.get(addr, 0) + 1
        if n <= 3:
            hypr(env, "dispatch", "closewindow", f"address:{addr}")
        elif c.get("pid"):
            try:
                os.kill(c["pid"], signal.SIGKILL)
            except OSError:
                pass
        notify(reason, key=f"win-{cls}")
        state.add_block()
    for addr in list(_close_attempts):
        if addr not in seen:
            del _close_attempts[addr]
    return True


def sync_keybinds(env, desk):
    """Add (or remove) lockin's Hyprland shortcuts at runtime with `hyprctl keyword`, so
    turning them on and off in Settings never edits your hyprland.conf. Re-applied every
    15 s because `hyprctl reload` drops runtime binds."""
    try:
        binds = json.loads(hypr(env, "binds", "-j") or "[]")
    except ValueError:
        return
    prefix = f"{SELF} "
    ours = [b for b in binds if b.get("dispatcher") == "exec" and str(b.get("arg", "")).startswith(prefix)]
    wanted = {}
    if desk["keybinds"]:
        for k, action in KEY_ACTIONS.items():
            try:
                mask, key, canon = parse_combo(desk[k])
            except ValueError:
                continue
            wanted[(mask, key.upper())] = (canon, prefix + action)
    have = {(b.get("modmask"), str(b.get("key", "")).upper()): b.get("arg") for b in ours}
    for (mask, key), arg in have.items():
        if wanted.get((mask, key), (None, None))[1] != arg:
            others = [b for b in binds if b.get("modmask") == mask and str(b.get("key", "")).upper() == key
                      and b not in ours]
            if not others:  # never unbind a shortcut of yours that shares the keys
                names = [n for n, bit in (("SUPER", 64), ("CTRL", 4), ("ALT", 8), ("SHIFT", 1)) if mask & bit]
                hypr(env, "keyword", "unbind", f"{' '.join(names)}, {key}")
    for (mask, key), (canon, arg) in wanted.items():
        if have.get((mask, key)) != arg:
            hypr(env, "keyword", "bind", f"{canon}, exec, {arg}")


# ---------------------------------------------------------------- Windows desktop enforcement
# Same rules as the Hyprland code above, with Win32 calls through ctypes (standard library only).
# Windows are matched by their program, not a window class: steam, discord.exe or a folder
# like */steamapps/common/* (every Steam game).

class _Win32:
    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt
        self.c, self.wt = ctypes, wt
        k32 = self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            self.dwm = ctypes.WinDLL("dwmapi")
            self.dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        except (OSError, AttributeError):
            self.dwm = None

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
        self.PE = PROCESSENTRY32W
        self.WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        sig = [  # (function, argument types, return type)
            (k32.CreateToolhelp32Snapshot, [wt.DWORD, wt.DWORD], wt.HANDLE),
            (k32.Process32FirstW, [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)], wt.BOOL),
            (k32.Process32NextW, [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)], wt.BOOL),
            (k32.OpenProcess, [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE),
            (k32.CloseHandle, [wt.HANDLE], wt.BOOL),
            (k32.TerminateProcess, [wt.HANDLE, wt.UINT], wt.BOOL),
            (k32.QueryFullProcessImageNameW, [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)], wt.BOOL),
            (k32.ProcessIdToSessionId, [wt.DWORD, ctypes.POINTER(wt.DWORD)], wt.BOOL),
            (u32.EnumWindows, [self.WNDENUMPROC, wt.LPARAM], wt.BOOL),
            (u32.EnumChildWindows, [wt.HWND, self.WNDENUMPROC, wt.LPARAM], wt.BOOL),
            (u32.IsWindowVisible, [wt.HWND], wt.BOOL),
            (u32.GetWindow, [wt.HWND, wt.UINT], wt.HWND),
            (u32.GetWindowTextLengthW, [wt.HWND], ctypes.c_int),
            (u32.GetWindowTextW, [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
            (u32.GetWindowThreadProcessId, [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
            (u32.PostMessageW, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
            (u32.RegisterHotKey, [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT], wt.BOOL),
            (u32.UnregisterHotKey, [wt.HWND, ctypes.c_int], wt.BOOL),
            (u32.PeekMessageW, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT], wt.BOOL),
        ]
        for fn, args, res in sig:
            fn.argtypes, fn.restype = args, res

    def processes(self):
        """[(pid, exe name)] for every process."""
        c = self.c
        snap = self.k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == c.c_void_p(-1).value:
            return []
        out, e = [], self.PE()
        e.dwSize = c.sizeof(e)
        try:
            ok = self.k32.Process32FirstW(snap, c.byref(e))
            while ok:
                out.append((e.th32ProcessID, e.szExeFile))
                ok = self.k32.Process32NextW(snap, c.byref(e))
        finally:
            self.k32.CloseHandle(snap)
        return out

    def path(self, pid):
        h = self.k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf, n = self.c.create_unicode_buffer(1024), self.wt.DWORD(1024)
            return buf.value if self.k32.QueryFullProcessImageNameW(h, 0, buf, self.c.byref(n)) else ""
        finally:
            self.k32.CloseHandle(h)

    def session(self, pid):
        s = self.wt.DWORD()
        return s.value if self.k32.ProcessIdToSessionId(pid, self.c.byref(s)) else None

    def terminate(self, pid):
        h = self.k32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if not h:
            return False
        try:
            return bool(self.k32.TerminateProcess(h, 1))
        finally:
            self.k32.CloseHandle(h)

    def pid_of(self, hwnd):
        pid = self.wt.DWORD()
        self.u32.GetWindowThreadProcessId(hwnd, self.c.byref(pid))
        return pid.value

    def _cloaked(self, hwnd):  # hidden Store-app windows that are "visible" but not on screen
        if not self.dwm:
            return False
        v = self.wt.DWORD()
        return self.dwm.DwmGetWindowAttribute(hwnd, 14, self.c.byref(v), self.c.sizeof(v)) == 0 and v.value != 0

    def windows(self):
        """[(hwnd, pid, exe path, title)] for visible top-level windows with a title."""
        hwnds = []
        cb = self.WNDENUMPROC(lambda h, _: hwnds.append(h) or True)
        self.u32.EnumWindows(cb, 0)
        out = []
        for h in hwnds:
            if (not self.u32.IsWindowVisible(h) or self.u32.GetWindow(h, 4)  # GW_OWNER: skip dialogs/popups
                    or self.u32.GetWindowTextLengthW(h) == 0 or self._cloaked(h)):
                continue
            pid = self.pid_of(h)
            path = self.path(pid)
            if win_names(path)[0] == "applicationframehost":  # a Store app: its real process owns a child window
                kids = []
                kcb = self.WNDENUMPROC(lambda k, _: kids.append(k) or True)
                self.u32.EnumChildWindows(h, kcb, 0)
                for k in kids:
                    kp = self.pid_of(k)
                    if kp and kp != pid:
                        pid, path = kp, self.path(kp)
                        break
            n = self.u32.GetWindowTextLengthW(h)
            buf = self.c.create_unicode_buffer(n + 1)
            self.u32.GetWindowTextW(h, buf, n + 1)
            out.append((h, pid, path, buf.value))
        return out

    def close(self, hwnd):
        self.u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE, like clicking the X


_win = None


def win32():
    global _win
    if _win is None:
        _win = _Win32()
    return _win


def win_window_reason(path, rules, browser_stale):
    """Why a window should close, or None. Pure, so it can be tested anywhere."""
    stem, name, _ = win_names(path)
    if not path or stem in WIN_PROTECTED:
        return None
    is_browser = win_matches(path, rules["browser_classes"])
    if win_matches(path, rules["blocked_windows"]):
        return f"{name} is blocked while you study"
    if is_browser and browser_stale:
        return "Browser closed: the lockin extension isn't running in it"
    if rules["allowed_windows"] and not is_browser and not win_matches(path, rules["allowed_windows"]):
        return f"{name} isn't on this profile's app list"
    return None


def win_kill_processes(patterns):
    if not patterns:
        return
    w, me = win32(), os.getpid()
    mine = w.session(me)
    by_path = any("/" in p or "\\" in p for p in patterns)  # folder patterns need the full path
    for pid, exe in w.processes():
        if pid in (0, 4, me) or win_names(exe)[0] in WIN_PROTECTED:
            continue
        target = (w.path(pid) or exe) if by_path else exe
        if not win_matches(target, patterns) or w.session(pid) != mine:
            continue  # only programs in your own desktop session
        if w.terminate(pid):
            notify(f"Closed {exe}. Not now.", key=f"kill-{exe.lower()}")


def win_enforce_windows(state, rules):
    w = win32()
    browser_stale = time.time() - state.last_heartbeat() > HEARTBEAT_GRACE
    seen = set()
    for hwnd, pid, path, _title in w.windows():
        if pid == os.getpid():
            continue
        reason = win_window_reason(path, rules, browser_stale)
        if not reason:
            continue
        seen.add(hwnd)
        n = _close_attempts[hwnd] = _close_attempts.get(hwnd, 0) + 1
        if n <= 3:
            w.close(hwnd)
        else:
            w.terminate(pid)  # it ignored polite closing
        notify(reason, key=f"win-{win_names(path)[1]}")
        state.add_block()
    for hwnd in list(_close_attempts):
        if hwnd not in seen:
            del _close_attempts[hwnd]
    return True


def enforce_desktop(state, rules):
    """Close blocked apps and windows. Returns False if window rules can't run (no Hyprland)."""
    if WINDOWS:
        win_kill_processes(rules["blocked_apps"])
        return win_enforce_windows(state, rules)
    kill_processes(rules["blocked_apps"])
    return enforce_windows(state, rules)


def _win_toast(msg, urgent=False):
    """A Windows notification through the built-in PowerShell (no extra modules needed)."""
    import base64
    b64 = base64.b64encode(msg.encode("utf-8")).decode()
    script = (
        f"$m=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'));"
        "$null=[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime];"
        "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$t=$x.GetElementsByTagName('text');"
        "$null=$t.Item(0).AppendChild($x.CreateTextNode('lockin'));"
        "$null=$t.Item(1).AppendChild($x.CreateTextNode($m));"
        + ("$x.DocumentElement.SetAttribute('duration','long');" if urgent else "")
        + "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")
    ps = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen([str(ps), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                      "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))


def win_hotkey(combo):
    """'CTRL ALT, L' -> (RegisterHotKey modifiers, virtual-key code, canonical text)."""
    mask, key, canon = parse_combo(combo)
    mods = 0x4000  # MOD_NOREPEAT: holding the keys fires once
    for bit, flag in ((1, 0x4), (4, 0x2), (8, 0x1), (64, 0x8)):  # SHIFT, CTRL, ALT, WIN
        if mask & bit:
            mods |= flag
    k = key.upper()
    if re.fullmatch(r"[A-Z0-9]", k):
        vk = ord(k)
    elif re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", k):
        vk = 0x6F + int(k[1:])
    else:
        raise ValueError("On Windows, use a letter, a number or F1 to F24.")
    return mods, vk, canon


class WinHotkeys(threading.Thread):
    """Global shortcuts on Windows. A hotkey belongs to the thread that registered it, so
    this thread owns them all and re-registers whenever Settings change."""

    def __init__(self, state):
        super().__init__(daemon=True, name="hotkeys")
        self.state, self.want, self.have = state, {}, None

    def configure(self, desk):
        want = {}
        if desk["keybinds"]:
            for k, action in KEY_ACTIONS.items():
                try:
                    mods, vk, canon = win_hotkey(desk[k])
                    want[(mods, vk)] = (canon, action)
                except ValueError:
                    pass
        self.want = want

    def run(self):
        w = win32()
        self.tid = threading.get_native_id()
        msg, ids = w.wt.MSG(), {}
        while True:
            want = self.want
            if want != self.have:
                for i in ids:
                    w.u32.UnregisterHotKey(None, i)
                ids = {}
                for i, ((mods, vk), (canon, action)) in enumerate(want.items(), start=1):
                    if w.u32.RegisterHotKey(None, i, mods, vk):
                        ids[i] = action
                    else:
                        notify(f"Couldn't use {canon} as a shortcut: another app already has it. Pick other keys in Settings.",
                               key=f"hotkey-{canon}")
                self.have = want
            while w.u32.PeekMessageW(w.c.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == 0x0312 and msg.wParam in ids:  # WM_HOTKEY
                    threading.Thread(target=desktop_action, args=(self.state, ids[msg.wParam]), daemon=True).start()
            time.sleep(0.05)


def desktop_action(state, action):
    """What a shortcut does, run inside the daemon (Windows) - same as the lockin quick /
    break-or-resume / next-subject commands that the Hyprland binds call."""
    try:
        st = state.status()
        s = st["session"]
        if action == "quick":
            if s:
                return notify(status_line(st), key="key")
            last = load_json(LAST_FILE, None) or {}
            mode = last.get("mode") if last.get("mode") in MODES else "pomodoro"
            profile = last.get("profile") if last.get("profile") in st["profiles"] else st["default_profile"]
            return state.start(mode, last.get("subject"), profile, minutes=last.get("minutes") or (50 if mode == "timer" else 0),
                               focus=last.get("focus") or st["pomodoro"]["focus"], brk=last.get("break") or st["pomodoro"]["break"])
        if not s:
            return notify("No session is running.", key="key")
        if action == "break-or-resume":
            if s["phase"] == "break":
                return state.skip_break()
            if s["mode"] == "pomodoro" and s["reached"]:
                return state.start_break(s["pomo"]["break"], s["pomo"]["focus"])
            return notify(status_line(st), key="key")
        if action == "next-subject":
            names = [x["name"] for x in st["subjects"]]
            nxt = names[(names.index(s["subject"]) + 1) % len(names)] if s["subject"] in names else names[0]
            state.switch_subject(nxt)
            return notify(f"Now studying {nxt}.", key="key")
    except (ValueError, PermissionError) as e:
        notify(str(e), key="key")


class Jobs:
    """Runs every 15 s next to the enforcer: scheduled sessions, the daily-goal and
    weekly-report notifications, and the Hyprland shortcuts."""

    def __init__(self, state):
        self.state = state
        self.hotkeys = None  # WinHotkeys on Windows
        self.notified = load_json(NOTIFIED_FILE, {})
        if not isinstance(self.notified, dict):
            self.notified = {}
        self.next_run = 0

    def _save(self):
        for k in ("fired", "warned"):
            self.notified[k] = self.notified.get(k, [])[-200:]
        try:
            write_atomic(NOTIFIED_FILE, json.dumps(self.notified))
        except OSError:
            pass

    def run(self, force=False):
        if not force and time.time() < self.next_run:
            return
        self.next_run = time.time() + 15
        cfg, _ = load_config_or_defaults()
        for job in (self.schedule, self.goal, self.weekly, self.keybinds):
            try:
                job(cfg)
            except Exception as e:  # one broken job mustn't stop the others
                print(f"{job.__name__} error: {e!r}", file=sys.stderr)

    @staticmethod
    def _key(e, at):
        return f"{at:%Y-%m-%d %H:%M}|{e['mode']}|{e['subject']}"

    def skip_past(self, entries):
        """After saving settings, don't fire a scheduled session whose time already passed today."""
        now = datetime.now()
        fired = self.notified.setdefault("fired", [])
        for e in entries:
            for at in occurrences(e, now):
                if at <= now and self._key(e, at) not in fired:
                    fired.append(self._key(e, at))
        self._save()

    def schedule(self, cfg):
        now = datetime.now()
        fired = self.notified.setdefault("fired", [])
        warned = self.notified.setdefault("warned", [])
        changed = False
        for e in schedule_cfg(cfg):
            for at in occurrences(e, now):
                k = self._key(e, at)
                secs = (at - now).total_seconds()
                if 0 < secs <= 300 and k not in warned:
                    warned.append(k)
                    changed = True
                    notify(f"In {math.ceil(secs / 60)} min: {describe_entry(e)}. Wrap up what you're doing.", key="sched-warn")
                if -900 < secs <= 0 and k not in fired:
                    fired.append(k)
                    changed = True
                    if self.state.session:
                        notify(f"Skipped the scheduled {describe_entry(e)}: a session is already running.")
                        continue
                    try:
                        self.state.start(e["mode"], e["subject"], e["profile"] or cfg.get("default_profile", "general"),
                                         minutes=e["minutes"], focus=e["minutes"], brk=e["break"], why="Scheduled. ")
                    except ValueError as err:
                        notify(f"Couldn't start the scheduled session: {err}")
        if changed:
            self._save()

    def goal(self, cfg):
        goal = daily_goal(cfg)
        today = date.today().isoformat()
        if not goal or not self.state.session or self.notified.get("goal") == today:
            return
        if today_total(self.state.live_seg()) >= goal:
            self.notified["goal"] = today
            self._save()
            notify(f"Daily goal reached: {human(goal)}. Nice work.", key="goal", sound=True)

    def weekly(self, cfg):
        if not cfg.get("weekly_notification", True):
            return
        now = datetime.now()
        monday = now.date() - timedelta(days=now.weekday())
        weeks_ago = 0 if (now.weekday() == 6 and now.hour >= 20) else 1
        week = (monday - timedelta(weeks=weeks_ago)).isoformat()
        if self.notified.get("week", "") >= week:
            return
        self.notified["week"] = week
        self._save()
        r = compute_stats(self.state.live_seg(), daily_goal(cfg), weeks_ago)["report"]
        if r["total"] < 60:
            return
        msg = [f"{'This' if weeks_ago == 0 else 'Last'} week: {human(r['total'])}"]
        diff = r["total"] - r["prev_total"]
        if r["prev_total"] and abs(diff) >= 60:
            msg[0] += f", {human(abs(diff))} {'more' if diff > 0 else 'less'} than the week before."
        else:
            msg[0] += "."
        if r["best_day"]:
            d = date.fromisoformat(r["best_day"]["date"])
            msg.append(f"Best day: {DAY_NAMES[d.weekday()]}, {human(r['best_day']['total'])}.")
        if r["subjects"]:
            msg.append(f"Most time on {r['subjects'][0]['name']}.")
        if r["goal"]:
            msg.append(f"Goal met on {r['goal_days']} of {r['days_counted']} days.")
        notify(" ".join(msg), key="weekly")

    def keybinds(self, cfg):
        if WINDOWS:
            if self.hotkeys:
                self.hotkeys.configure(desktop_cfg(cfg))
            return
        env = hypr_env()
        if env:
            sync_keybinds(env, desktop_cfg(cfg))


def enforcer_loop(state, jobs, interval):
    warned = False
    while True:
        try:
            state.tick()
            s = state.session
            if s and state.locked():
                if not enforce_desktop(state, s["rules"]) and not warned:
                    print("Hyprland not found - window rules inactive", file=sys.stderr)
                    warned = True
            jobs.run()
        except Exception as e:
            print(f"enforcer error: {e!r}", file=sys.stderr)
        time.sleep(interval)


# ---------------------------------------------------------------- HTTP API + dashboard

def make_handler(state, jobs=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", headers=None):
            data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            path, _, query = self.path.partition("?")
            q = urllib.parse.parse_qs(query)
            try:
                if path == "/api/status":
                    m = re.search(r"browser=([\w-]+)", query)
                    if m:
                        state.heartbeat(m.group(1))
                    return self._send(200, state.status(lite="lite=1" in query))
                if path == "/api/report":
                    cfg, _ = load_config_or_defaults()
                    n = min(520, max(0, whole((q.get("weeks_ago") or ["0"])[0], "weeks_ago")))
                    return self._send(200, compute_stats(state.live_seg(), daily_goal(cfg), n)["report"])
                if path == "/api/settings":
                    return self._send(200, settings_view(state))
                m = re.fullmatch(r"/api/export/(sessions|subjects|days)\.csv", path)
                if m:
                    name = f"lockin-{m.group(1)}-{date.today().isoformat()}.csv"
                    return self._send(200, export_csv(m.group(1)), "text/csv; charset=utf-8",
                                      {"Content-Disposition": f'attachment; filename="{name}"'})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # answer with an error instead of dropping the connection
                print(f"GET {path} error: {e!r}", file=sys.stderr)
                return self._send(500, {"error": f"lockin hit an error: {e}"})
            if path in WEB_FILES:
                name, ctype = WEB_FILES[path]
                try:
                    return self._send(200, (WEB_DIR / name).read_text(encoding="utf-8"), ctype)
                except OSError:
                    return self._send(500, f"{name} is missing. Run install.sh again.", "text/plain")
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Lockin") != "1":
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 256 * 1024:
                    raise ValueError("Request is too big.")
                d = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(d, dict):
                    raise ValueError("Send a JSON object.")
                path = self.path.split("?")[0]
                if path == "/api/start":
                    state.start(d.get("mode", "timer"), d.get("subject"),
                                d.get("profile") or load_config().get("default_profile", "general"),
                                d.get("minutes", 0), d.get("focus"), d.get("break"))
                elif path == "/api/minimum":
                    state.set_target(d.get("minutes", 0), d.get("secret"))
                elif path == "/api/extend":
                    state.extend(d.get("minutes", 0))
                elif path == "/api/subject":
                    state.switch_subject(d.get("subject"))
                elif path == "/api/break":
                    state.start_break(d.get("break", 10), d.get("next", 50), d.get("secret"))
                elif path == "/api/skip-break":
                    state.skip_break()
                elif path == "/api/stop":
                    state.stop(d.get("secret"))
                elif path == "/api/subjects":
                    s = state.session
                    edit_subjects(d.get("action"), d.get("name"), d.get("new_name"),
                                  current=s["subject"] if s else None)
                elif path == "/api/block":
                    state.add_block()
                    return self._send(200, {"ok": True})
                elif path == "/api/settings":
                    return self._send(200, save_settings(state, d.get("values"), jobs))
                elif path == "/api/settings/reset":
                    return self._send(200, reset_settings(state))
                else:
                    return self._send(404, {"error": "not found"})
                return self._send(200, state.status())
            except SettingsLocked as e:
                return self._send(409, {"error": str(e)})
            except SettingsInvalid as e:
                return self._send(400, {"error": str(e), "fields": e.fields})
            except PermissionError as e:
                return self._send(403, {"error": str(e)})
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})

    return Handler


def run_daemon():
    if sys.stdout is None or sys.stderr is None:  # started by pythonw.exe (Task Scheduler): no console
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        log = STATE_DIR / "daemon.log"
        if log.exists() and log.stat().st_size > 1_000_000:
            log.unlink()
        sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)
    # Start even if config.toml is broken or deleted: otherwise breaking the config
    # and killing the daemon would end enforcement of a running session.
    cfg, err = load_config_or_defaults()
    if err:
        print(f"{err} Using defaults until it's fixed.", file=sys.stderr)
    state = State()
    jobs = Jobs(state)
    port = int(cfg.get("port", 7777))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, jobs))
    except OSError as e:  # usually: lockin is already running
        print(f"can't listen on 127.0.0.1:{port} ({e.strerror}). Is lockin already running?", file=sys.stderr)
        sys.exit(1)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if WINDOWS:
        jobs.hotkeys = WinHotkeys(state)
        jobs.hotkeys.start()
    print(f"lockin on http://127.0.0.1:{port}", flush=True)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    # 1-5 s: a huge check_interval would otherwise let games run between checks
    interval = min(5.0, max(1.0, float(cfg_num(cfg.get("check_interval"), 2, 1, 5))))
    enforcer_loop(state, jobs, interval)


# ---------------------------------------------------------------- CLI

def _port():
    return int(load_config_or_defaults()[0].get("port", 7777))


def api(method, path, data=None, quiet=False):
    req = urllib.request.Request(
        f"http://127.0.0.1:{_port()}{path}", method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", "X-Lockin": "1"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            body = r.read()
            return json.loads(body) if r.headers.get_content_type() == "application/json" else body.decode()
    except urllib.error.HTTPError as e:
        err = json.loads(e.read()).get("error", str(e))
        if e.code == 403:
            raise PermissionError(err)
        if quiet:
            raise ValueError(err)
        sys.exit(f"error: {err}")
    except urllib.error.URLError:
        if quiet:
            raise ConnectionError("lockin isn't running")
        sys.exit("lockin isn't running - start it with: " + RESTART_HINT)


def with_password(method, path, data):
    """Try the action; if the daemon wants the password/phrase, ask and retry."""
    try:
        return api(method, path, data)
    except PermissionError:
        s = api("GET", "/api/status?lite=1")["session"]
        if s and s["needs_password"]:
            given = getpass.getpass("Password: ")
        else:
            given = input(f'Minimum not reached. Type "{STOP_PHRASE}": ')
        try:
            return api(method, path, {**data, "secret": given})
        except PermissionError as e:
            sys.exit(f"error: {e}")


def parse_minutes(text):
    if text.isdigit():
        return int(text)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?", text.strip().lower())
    if not m or not any(m.groups()):
        raise argparse.ArgumentTypeError("use 90, 90m, 2h or 1h30m")
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def hm(sec):
    sec = max(0, int(sec))
    h, m = divmod(sec // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {sec % 60:02d}s"


def status_line(st):
    """One line describing the session, for the CLI, notifications and Waybar tooltips."""
    s = st["session"]
    if not s:
        return "Not studying right now."
    el = st["now"] - s["phase_started"]
    if s["phase"] == "break":
        p = s["pomo"]
        return f"Break: {clock(p['break_ends'] - st['now'])} left, then {p['next_focus']} min of {s['subject']}."
    if not s["target"]:
        return f"{s['subject']}: {clock(el)} so far."
    if s["reached"]:
        return f"{s['subject']}: minimum done, {clock(el - s['target'])} extra."
    return f"{s['subject']}: {clock(s['target'] - el)} until you can stop."


def print_status(st):
    s = st["session"]
    if not s:
        print("Not studying right now.")
    else:
        el = st["now"] - s["phase_started"]
        if s["phase"] == "break":
            p = s["pomo"]
            print(f"Break  {hm(p['break_ends'] - st['now'])} left, then {p['next_focus']} min of {s['subject']}")
        else:
            label = {"timer": "Timer", "countup": "Count up", "pomodoro": f"Pomodoro, block {(s['pomo'] or {}).get('cycle', 1)}"}[s["mode"]]
            line = f"{label}  {s['subject']}  {hm(el)} in"
            if s["target"]:
                line += "  (minimum done, stop any time)" if s["reached"] else f"  ({hm(s['target'] - el)} to minimum)"
            print(line + f"  | {s['blocks']} blocked")
    if "stats" in st:
        stt = st["stats"]
        goal = f" of {human(stt['goal'])}" if stt.get("goal") else ""
        print(f"Today {human(stt['today'])}{goal}   this week {human(stt['report']['total'])}   streak {stt['streak']} days")


def print_report(r):
    start, end = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
    print(f"Week of {start:%d %b} to {end:%d %b}: {human(r['total'])}", end="")
    if r["prev_total"]:
        diff = r["total"] - r["prev_total"]
        print(f" ({human(abs(diff))} {'more' if diff >= 0 else 'less'} than the week before)", end="")
    print()
    for d in r["days"]:
        dd = date.fromisoformat(d["date"])
        if not d["future"]:
            print(f"  {DAY_NAMES[dd.weekday()]:<10} {human(d['total']):>12}")
    for s in r["subjects"]:
        print(f"  {s['name']:<22} {human(s['sec']):>12}   week before {human(s['prev'])}")
    print(f"  {r['sessions']} sessions, {r['blocked']} blocked attempts"
          + (f", goal met on {r['goal_days']} of {r['days_counted']} days" if r["goal"] else ""))


def waybar_json(st, err=None):
    if err:
        return {"text": "lockin off", "tooltip": "lockin isn't running. Try: systemctl --user restart lockin", "class": "offline"}
    if not st.get("desktop", {}).get("waybar", True):
        return {"text": "", "class": "off"}
    s, stt = st["session"], st["stats"]
    today = f"Today {human(stt['today'])}" + (f" of {human(stt['goal'])}" if stt.get("goal") else "")
    if not s:
        text = short_hm(stt["today"]) + (f" / {short_hm(stt['goal'])}" if stt.get("goal") else " today")
        tip = "Not studying. " + today + "."
        if st.get("next_scheduled"):
            n = st["next_scheduled"]
            tip += f"\nNext: {datetime.fromtimestamp(n['at']):%a %H:%M}, {n['text']}."
        pct = min(100, round(stt["today"] / stt["goal"] * 100)) if stt.get("goal") else 0
        return {"text": text, "tooltip": tip + "\nClick to open the dashboard.", "class": "idle", "percentage": pct}
    el = st["now"] - s["phase_started"]
    if s["phase"] == "break":
        left = s["pomo"]["break_ends"] - st["now"]
        return {"text": f"Break {clock(left)}", "tooltip": status_line(st) + "\n" + today, "class": "break"}
    if s["mode"] == "countup" or s["reached"]:
        over = s["reached"] and s["target"]
        text = f"{s['subject']} {'+' + clock(el - s['target']) if over else clock(el)}"
        cls = "over" if over else "focus"
    else:
        text, cls = f"{s['subject']} {clock(s['target'] - el)}", "focus"
    pct = min(100, round(el / s["target"] * 100)) if s["target"] else 0
    return {"text": text, "tooltip": status_line(st) + "\n" + today, "class": cls, "percentage": pct}


def short_hm(sec):
    m = round(sec / 60)
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m}m"


def cmd_waybar(follow):
    if WINDOWS:
        sys.exit("Waybar is Linux-only. On Windows, use the dashboard or the keyboard shortcuts in Settings.")
    st, err, fetched = None, None, 0
    while True:
        if time.time() - fetched >= 5 or (st and st.get("session") and _phase_over(st)):
            try:
                st, err = api("GET", "/api/status", quiet=True), None
                st["_local"] = time.time()
            except (ConnectionError, ValueError, OSError, PermissionError) as e:
                st, err = None, str(e)
            fetched = time.time()
        if st:  # move the clock forward locally between fetches
            st = dict(st, now=st["now"] + (time.time() - st["_local"]), _local=time.time())
        try:
            print(json.dumps(waybar_json(st, err)), flush=True)
        except BrokenPipeError:
            return
        if not follow:
            return
        time.sleep(1)


def _phase_over(st):
    s = st["session"]
    if s["phase"] == "break":
        return st["now"] >= s["pomo"]["break_ends"]
    return not s["reached"] and st["now"] - s["phase_started"] >= s["target"]


def cmd_quick():
    st = api("GET", "/api/status")
    if st["session"]:
        notify(status_line(st), key="quick")
        return print(status_line(st))
    last = st.get("last") or {}
    mode = last.get("mode") if last.get("mode") in MODES else "pomodoro"
    body = {"mode": mode, "subject": last.get("subject"),
            "profile": last.get("profile") if last.get("profile") in st["profiles"] else None}
    if mode == "pomodoro":
        body.update(focus=last.get("focus") or st["pomodoro"]["focus"], **{"break": last.get("break") or st["pomodoro"]["break"]})
    else:
        body["minutes"] = last.get("minutes") or (50 if mode == "timer" else 0)
    try:
        st = api("POST", "/api/start", body, quiet=True)
    except ValueError as e:
        notify(f"Couldn't start: {e}")
        sys.exit(f"error: {e}")
    print_status(st)


def cmd_break_or_resume():
    st = api("GET", "/api/status")
    s = st["session"]
    if not s:
        notify("No session is running.", key="key")
        return print("No session is running.")
    if s["phase"] == "break":
        return print_status(api("POST", "/api/skip-break", {}))
    if s["mode"] == "pomodoro" and s["reached"]:
        p = s["pomo"]
        return print_status(api("POST", "/api/break", {"break": p["break"], "next": p["focus"]}))
    notify(status_line(st), key="key")
    print(status_line(st))


def cmd_passwd():
    old = load_secret()
    if old:
        if SYSTEM_SECRET.exists():
            sys.exit(f"Password is hardened in {SYSTEM_SECRET}. An administrator has to remove it first.")
        if not check_pw(old, getpass.getpass("Current password: ")):
            sys.exit("wrong password")
    pw = getpass.getpass("New early-quit password (let someone else type it): ")
    if len(pw) < 8 or pw != getpass.getpass("Again: "):
        sys.exit("passwords didn't match or shorter than 8 chars")
    salt = secrets.token_hex(16)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    USER_SECRET.write_text(json.dumps({"salt": salt, "hash": hash_pw(pw, salt)}), encoding="utf-8")
    USER_SECRET.chmod(0o600)
    print("Saved. Applies from the next session.")


def cmd_harden_windows():
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        sys.exit("Run this from a terminal opened with 'Run as administrator': lockin harden")
    if not USER_SECRET.exists():
        sys.exit("Set a password first (in a normal terminal) with: lockin passwd")
    SYSTEM_SECRET.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(USER_SECRET, SYSTEM_SECRET)
    # Only Administrators and SYSTEM may change it; everyone can read it. SIDs, so it works in any language.
    r = subprocess.run(["icacls", str(SYSTEM_SECRET.parent), "/inheritance:r", "/grant:r",
                        "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-545:(OI)(CI)RX", "/T"],
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"Copied, but couldn't lock the folder down: {r.stdout or r.stderr}")
    print(f"Copied to {SYSTEM_SECRET}. Deleting your copy no longer removes the lock "
          "(changing it now needs an administrator).")


def cmd_harden():
    if WINDOWS:
        return cmd_harden_windows()
    import pwd
    if os.geteuid() != 0 or "SUDO_USER" not in os.environ:
        sys.exit("run as: sudo lockin harden")
    src = Path(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir) / ".config/lockin/secret.json"
    if not src.exists():
        sys.exit("set a password first with: lockin passwd")
    SYSTEM_SECRET.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, SYSTEM_SECRET)
    SYSTEM_SECRET.chmod(0o644)
    print(f"Copied to {SYSTEM_SECRET}. Deleting your copy no longer removes the lock.")


def main():
    ap = argparse.ArgumentParser(prog="lockin", description="Study tracker that locks you in.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon")
    t = sub.add_parser("timer"); t.add_argument("duration", type=parse_minutes)
    c = sub.add_parser("countup"); c.add_argument("--min", type=parse_minutes, default=0)
    p = sub.add_parser("pomo"); p.add_argument("--focus", type=int); p.add_argument("--break", dest="brk", type=int)
    for x in (t, c, p):
        x.add_argument("-s", "--subject"); x.add_argument("-p", "--profile")
    b = sub.add_parser("break"); b.add_argument("--break", dest="brk", type=int); b.add_argument("--next", type=int)
    sub.add_parser("skip-break")
    sj = sub.add_parser("subject"); sj.add_argument("name")
    m = sub.add_parser("min"); m.add_argument("duration", type=parse_minutes)
    e = sub.add_parser("extend"); e.add_argument("duration", type=parse_minutes)
    r = sub.add_parser("report"); r.add_argument("--weeks-ago", type=int, default=0)
    x = sub.add_parser("export"); x.add_argument("what", choices=["sessions", "subjects", "days"])
    w = sub.add_parser("waybar"); w.add_argument("--follow", action="store_true")
    for name in ("status", "stats", "stop", "passwd", "harden", "quick", "break-or-resume", "next-subject"):
        sub.add_parser(name)
    a = ap.parse_args()

    if a.cmd == "daemon":
        return run_daemon()
    if a.cmd == "passwd":
        return cmd_passwd()
    if a.cmd == "harden":
        return cmd_harden()
    if a.cmd == "waybar":
        return cmd_waybar(a.follow)
    if a.cmd == "quick":
        return cmd_quick()
    if a.cmd == "break-or-resume":
        return cmd_break_or_resume()
    if a.cmd == "next-subject":
        try:
            st = api("POST", "/api/subject", {"subject": _next_subject_name()}, quiet=True)
        except ValueError as err:
            notify(str(err), key="key")
            sys.exit(f"error: {err}")
        notify(f"Now studying {st['session']['subject']}.", key="key")
        return print_status(st)
    if a.cmd == "export":
        return sys.stdout.write(api("GET", f"/api/export/{a.what}.csv"))
    if a.cmd == "report":
        return print_report(api("GET", f"/api/report?weeks_ago={max(0, a.weeks_ago)}"))
    if a.cmd in ("timer", "countup", "pomo"):
        body = {"mode": {"pomo": "pomodoro"}.get(a.cmd, a.cmd), "subject": a.subject, "profile": a.profile}
        if a.cmd == "timer":
            body["minutes"] = a.duration
        elif a.cmd == "countup":
            body["minutes"] = a.min
        else:
            body.update(focus=a.focus, **{"break": a.brk})
        return print_status(api("POST", "/api/start", body))
    if a.cmd == "break":
        st = api("GET", "/api/status")
        s = st["session"] or {}
        pomo = s.get("pomo") or {}
        body = {"break": a.brk or pomo.get("break") or st["pomodoro"]["break"],
                "next": a.next or pomo.get("focus") or st["pomodoro"]["focus"]}
        return print_status(with_password("POST", "/api/break", body))
    if a.cmd == "skip-break":
        return print_status(api("POST", "/api/skip-break", {}))
    if a.cmd == "subject":
        return print_status(api("POST", "/api/subject", {"subject": a.name}))
    if a.cmd == "min":
        return print_status(with_password("POST", "/api/minimum", {"minutes": a.duration}))
    if a.cmd == "extend":
        return print_status(api("POST", "/api/extend", {"minutes": a.duration}))
    if a.cmd == "stop":
        with_password("POST", "/api/stop", {})
        return print("Session saved. Apps unlocked.")
    st = api("GET", "/api/status")
    print_status(st)
    if a.cmd == "stats":
        print()
        for name, v in sorted(st["stats"]["subjects"].items(), key=lambda kv: -kv[1]["week"]):
            print(f"  {name:<22} today {human(v['today']):>12}   this week {human(v['week']):>12}   all {human(v['all']):>12}")


def _next_subject_name():
    st = api("GET", "/api/status")
    if not st["session"]:
        raise ValueError("No session is running.")
    names = [s["name"] for s in st["subjects"]]
    cur = st["session"]["subject"]
    return names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]


if __name__ == "__main__":
    try:
        main()
    except ConfigError as e:
        sys.exit(str(e))
