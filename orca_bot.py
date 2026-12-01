#!/usr/bin/env python3
"""
ORCA job queue controlled from Telegram, with a desktop window.

Install with a launcher icon: bash install.sh (see README.md).
On first launch a setup window asks for the bot token, chat id and ORCA path.

Launch settings live in ~/.config/orca-bot/orca_bot.env (or next to this script);
environment variables take precedence:
    ORCA_BOT_TOKEN=...        bot token from @BotFather (one bot per computer)
    ORCA_BOT_CHAT_ID=...      chat that is allowed to control the bot
    ORCA_BOT_USERS=...        comma-separated user ids allowed to control the bot
                              (required when ORCA_BOT_CHAT_ID is a group)
    ORCA_BOT_LANG=en|ru|uk    interface language (default: system locale)
    ORCA_PATH=...             path to orca (auto-detected if empty)
    MACHINE_NAME=...          computer name shown in messages (default: hostname)
    ORCA_MPI_ARGS=--oversubscribe
    MIN_FREE_GB=2             warn when free disk space drops below this

Everything else (method, basis, cores, pauses, quiet hours...) is changed from the chat: /set
Queue state is kept in ~/.local/state/orca-bot/ and survives restarts.

Usage:   python3 orca_bot.py            (with window)
         python3 orca_bot.py --no-gui   (headless: ssh, systemd)
         python3 orca_bot.py --setup    (open the setup window)
"""
__version__ = "1.0.1"

import argparse
import csv
import fcntl
import glob
import html
import io
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime

import telebot
from telebot import types

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("orca-bot")


# ============================================================
# LAUNCH SETTINGS AND MACHINE DETECTION
# ============================================================
CONFIG_DIR = os.path.expanduser(os.environ.get("ORCA_BOT_CONFIG_DIR", "~/.config/orca-bot"))
CONFIG_FILE = os.path.join(CONFIG_DIR, "orca_bot.env")
STATE_DIR = os.path.expanduser(os.environ.get("ORCA_BOT_STATE_DIR", "~/.local/state/orca-bot"))


def load_env_file(path):
    """Minimal KEY=VALUE loader (environment variables take precedence)."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


for _cfg in (CONFIG_FILE, os.path.join(SCRIPT_DIR, "orca_bot.env")):
    load_env_file(_cfg)


# ============================================================
# LOCALISATION
# Source strings are English; translations live in locales/<lang>.json,
# keyed by the English text. Missing keys fall back to English.
# ============================================================
LANGS = {"en": "English", "ru": "Русский", "uk": "Українська"}
LOCALE_DIR = os.path.join(SCRIPT_DIR, "locales")
LANG = "en"
_catalog = {}


def detect_lang():
    """Interface language from the system locale (uk/ru), otherwise English."""
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        code_ = (os.environ.get(var) or "").split(":")[0][:2].lower()
        if code_:
            return code_ if code_ in LANGS else "en"
    return "en"


def set_lang(code_):
    global LANG, _catalog
    code_ = (code_ or "").strip().lower()[:2]
    LANG = code_ if code_ in LANGS else "en"
    _catalog = {}
    if LANG != "en":
        try:
            with open(os.path.join(LOCALE_DIR, f"{LANG}.json"), encoding="utf-8") as f:
                _catalog = json.load(f)
        except Exception as e:
            log.warning("Translation %s not loaded: %s", LANG, e)


def tr(text, **kw):
    """Translate an English source string and fill in {placeholders}."""
    s = _catalog.get(text) or text
    return s.format(**kw) if kw else s


def N_(text):
    """Marks a string for translation without translating it yet (module-level constants)."""
    return text


def looks_like_orca(path):
    """The real ORCA (not the GNOME Orca screen reader): its modules sit next to the binary.
    ORCA 5: orca_scf; ORCA 6.1: orca_leanscf, orca_startup…"""
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False
    d = os.path.dirname(os.path.realpath(path))
    return any(os.path.exists(os.path.join(d, n)) for n in
               ("orca_scf", "orca_leanscf", "orca_startup", "orca_scfgrad", "orca_2mkl", "orca_mdci"))


def find_orca():
    """Looks for ORCA in common locations; the newest version comes first."""
    pats = ["~/orca*/orca", "~/*/orca*/orca", "~/*/*/orca*/orca", "/opt/orca*/orca", "/opt/*/orca*/orca",
            "/usr/local/orca*/orca", "/usr/local/*/orca*/orca", "/usr/local/bin/orca", "/opt/orca/orca"]
    found = []
    for p in pats:
        found += glob.glob(os.path.expanduser(p))
    w = shutil.which("orca")
    if w:
        found.append(w)
    found = [p for p in dict.fromkeys(os.path.abspath(p) for p in found) if looks_like_orca(p)]
    found.sort(key=lambda p: [int(x) for x in re.findall(r"\d+", p)], reverse=True)
    return found


def physical_cores():
    try:
        cores = set()
        phys = core = None
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("physical id"):
                    phys = line.split(":")[1].strip()
                elif line.startswith("core id"):
                    core = line.split(":")[1].strip()
                elif not line.strip():
                    if core is not None:
                        cores.add((phys, core))
                    phys = core = None
        if core is not None:
            cores.add((phys, core))
        if cores:
            return len(cores)
    except OSError:
        pass
    return os.cpu_count() or 1


def default_maxcore(nprocs):
    """~75% of RAM for all ORCA processes, in MB per core (a multiple of 100)."""
    try:
        with open("/proc/meminfo") as f:
            total_kb = int(next(l for l in f if l.startswith("MemTotal")).split()[1])
        return max(500, int(total_kb / 1024 * 0.75 / max(1, nprocs)) // 100 * 100)
    except Exception:
        return 1000


def read_config():
    global TELEGRAM_TOKEN, CHAT_ID, ORCA_PATH, MACHINE, ALLOWED_USERS
    TELEGRAM_TOKEN = os.environ.get("ORCA_BOT_TOKEN", "").strip()
    try:
        CHAT_ID = int(os.environ.get("ORCA_BOT_CHAT_ID", "0"))
    except ValueError:
        CHAT_ID = 0
    ALLOWED_USERS = {int(x) for x in re.findall(r"-?\d+", os.environ.get("ORCA_BOT_USERS", ""))}
    ORCA_PATH = os.path.expanduser(os.environ.get("ORCA_PATH", "").strip())
    if not ORCA_PATH:
        cands = find_orca()
        ORCA_PATH = cands[0] if cands else ""
    MACHINE = os.environ.get("MACHINE_NAME", "").strip() or socket.gethostname().split(".")[0]
    set_lang(os.environ.get("ORCA_BOT_LANG") or detect_lang())
    if TELEGRAM_TOKEN:
        bot.token = TELEGRAM_TOKEN


def write_config(values):
    """Saves launch settings to ~/.config/orca-bot/orca_bot.env (mode 600)."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    old = {}
    if os.path.isfile(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.strip().split("=", 1)
                    old[k.strip()] = v.strip()
    old.update({k: str(v) for k, v in values.items() if v is not None})
    fd = os.open(CONFIG_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# ORCA bot settings for this computer. Do not share this file: it contains the bot token.\n")
        for k, v in old.items():
            f.write(f"{k}={v}\n")
    os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)
    for k, v in values.items():
        if v is not None:
            os.environ[k] = str(v)
    read_config()


ORCA_MPI_ARGS = os.environ.get("ORCA_MPI_ARGS", "--oversubscribe").strip()
STATE_PATH = os.path.expanduser(os.environ.get("ORCA_BOT_STATE", os.path.join(STATE_DIR, "state.json")))
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "2"))
TELEGRAM_TOKEN, CHAT_ID, ORCA_PATH, MACHINE = "", 0, "", ""
ALLOWED_USERS = set()


class ConflictHandler(getattr(telebot, "ExceptionHandler", object)):
    """Handles error 409: the same bot is already running on another computer."""
    conflict_since = 0.0

    def handle(self, exception):
        if getattr(exception, "error_code", None) == 409:
            if not ConflictHandler.conflict_since:
                ConflictHandler.conflict_since = time.time()
                log.error("409 Conflict: this token is used by another running bot instance")
                notify(tr("⚠️ This bot is also running on another computer, so commands reach only one of them. "
                          "Create a separate bot in @BotFather for each machine."), "alert")
            time.sleep(30)
            return True
        return False


# All messages are sent as HTML, so file names with "_" and "*" do not break the markup.
# The token is set in read_config(); it may arrive later, from the setup window.
bot = telebot.TeleBot("0:not-configured", parse_mode="HTML", exception_handler=ConflictHandler())
read_config()

TG_LIMIT = 4000                 # Telegram limit is 4096, keep a margin
TG_UPLOAD_LIMIT = 50 * 1024**2  # bots can send files up to 50 MB
OK_MARK = b"ORCA TERMINATED NORMALLY"
HARTREE_KCAL = 627.5095
BOHR_A = 0.529177210903
IMAG_STEP = 0.15   # Å: displacement of the most mobile atom along the imaginary mode

# ------------------------------------------------------------
# Settings changed from the chat with /set
# ------------------------------------------------------------
DEFAULT_SETTINGS = {
    "method": "wB97X-D3",
    "basis": "def2-SVP",
    "aux": "def2/J",
    "ri": "RIJCOSX",
    "solv": "CPCM(Water)",
    # defaults fit this computer: physical cores and ~75% of memory
    "nprocs": int(os.environ.get("GEN_NPROCS") or physical_cores()),
    "maxcore": int(os.environ.get("GEN_MAXCORE") or default_maxcore(int(os.environ.get("GEN_NPROCS") or physical_cores()))),
    "rest": 10.0,
    "cool": 0,
    "coolmax": 30,
    "quiet": "",
    "autoretry": True,
    "maxretry": 2,
    "imagcut": 0,
    "autoxyz": True,
    "pic": True,
    "autoresume": True,
    "botprofile": True,
}
SETTINGS_HELP = {
    "method": N_("default method for /gen"),
    "basis": N_("default basis set"),
    "aux": N_("auxiliary basis set (def2/J)"),
    "ri": N_("RIJCOSX / RIJONX / none"),
    "solv": N_("solvent: water, toluene, CPCM(Water), none"),
    "nprocs": N_("cores per job (%pal)"),
    "maxcore": N_("memory per core, MB"),
    "rest": N_("pause between jobs, min"),
    "cool": N_("wait until the CPU cools down to N °C (0 = off)"),
    "coolmax": N_("maximum cooling wait, min"),
    "quiet": N_("quiet hours, e.g. 23-8 (off = disabled)"),
    "autoretry": N_("restart failed jobs (SCF, optimisation cycles) and imaginary frequencies"),
    "maxretry": N_("maximum consecutive restarts of one job"),
    "imagcut": N_("ignore imaginary frequencies below N cm⁻¹ in magnitude (0 = keep all)"),
    "autoxyz": N_("send the geometry after an optimisation"),
    "pic": N_("include a molecule rendering with the geometry"),
    "autoresume": N_("resume the queue after a restart"),
    "botprofile": N_("set the bot name and description in Telegram"),
    "lang": N_("interface language: en, ru, uk"),
}

# Profiles for /gen: (job keywords, extra block)
PROFILES = {
    "opt": ("Opt", ""),
    "freq": ("Freq", ""),
    "optfreq": ("Opt Freq", ""),
    "sp": ("", ""),
    "ts": ("OptTS Freq", "%geom\n   Calc_Hess true\n   Recalc_Hess 5\nend"),
}

STATUS_ICON = {"pending": "⏳", "running": "▶️", "done": "✅", "failed": "❌",
               "skipped": "⏩", "cancelled": "⏭", "excluded": "🚫"}


# ============================================================
# STATE
# ============================================================
class OrcaBotManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.settings = dict(DEFAULT_SETTINGS)
        self.work_dir = os.path.expanduser("~")

        # queue: list of dicts {name, status, energy, elapsed, note, started}
        self.run_dir = ""
        self.entries = []
        self.active = False         # the queue should run (for autoresume)

        self.is_running = False     # the queue thread is alive
        self.shutting_down = False
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.skip_current = False
        self.proc = None            # RunningProc
        self.current = None         # current queue entry
        self.parser = None          # OutParser of the current .out

        self.phase = ""             # calc | rest | cool
        self.start_time = 0.0
        self.queue_start = 0.0
        self.rest_until = 0.0

        self.pending_rm = {}
        self.pending_up = {}        # uploads waiting for overwrite confirmation
        self.digest = []            # results collected during quiet hours

    @property
    def current_out(self):
        if self.current and self.run_dir:
            return os.path.join(self.run_dir, self.current["name"][:-4] + ".out")
        return ""


manager = OrcaBotManager()


_save_lock = threading.Lock()


def save_state():
    with manager.lock:
        running = None
        if manager.proc and manager.current:
            running = {"name": manager.current["name"], "pid": manager.proc.pid}
        data = {
            "settings": manager.settings,
            "work_dir": manager.work_dir,
            "queue": {"run_dir": manager.run_dir, "entries": manager.entries,
                      "active": manager.active, "running": running},
        }
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = f"{STATE_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"   # one temp file per thread
        with _save_lock:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, STATE_PATH)
    except Exception as e:
        log.warning("State not saved: %s", e)


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("State not read: %s", e)
        return None
    for k, v in data.get("settings", {}).items():
        if k in DEFAULT_SETTINGS:
            manager.settings[k] = v
    if os.path.isdir(data.get("work_dir", "")):
        manager.work_dir = data["work_dir"]
    q = data.get("queue", {})
    manager.run_dir = q.get("run_dir", "")
    manager.entries = q.get("entries", [])
    manager.active = q.get("active", False)
    return q.get("running")


# ============================================================
# HELPERS
# ============================================================
def esc(s):
    return html.escape(str(s), quote=False)


def code(s):
    return f"<code>{esc(s)}</code>"


def strip_html(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def fmt_dur(sec):
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return tr("{h} h {m} min", h=h, m=m)
    if m:
        return tr("{m} min {s} s", m=m, s=s)
    return tr("{s} s", s=s)


def fmt_size(n):
    for unit in (N_("B"), N_("KB"), N_("MB"), N_("GB")):
        if n < 1024:
            return f"{n:.0f} {tr(unit)}" if unit == "B" else f"{n:.1f} {tr(unit)}"
        n /= 1024
    return f"{n:.1f} {tr('TB')}"


def clip(text, limit=TG_LIMIT):
    return text if len(text) <= limit else text[:limit] + "\n" + tr("…[truncated]")


def parse_bool(v):
    v = str(v).strip().lower()
    if v in ("1", "on", "yes", "true", "да", "вкл", "так", "увімк"):
        return True
    if v in ("0", "off", "no", "false", "нет", "выкл", "ні", "вимк"):
        return False
    raise ValueError(tr("expected on/off"))


def in_quiet(now=None):
    q = manager.settings.get("quiet") or ""
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", q)
    if not m:
        return False
    start, end = int(m.group(1)), int(m.group(2))
    h = (now or datetime.now()).hour
    return start <= h < end if start < end else (h >= start or h < end)


def notify(text, level="info", short=None):
    """
    level: info   — routine (started, pause): not sent during quiet hours;
           result — job outcome: collected into the summary during quiet hours;
           alert  — important: always sent (silently during quiet hours).
    Network errors never stop the queue.
    """
    quiet = in_quiet()
    if quiet and level == "info":
        return
    if quiet and level == "result":
        manager.digest.append(short or strip_html(text).split("\n")[0])
        return
    text = f"<i>{esc(MACHINE)}</i> · {text}"   # shows which computer the message comes from
    for attempt in range(3):
        try:
            bot.send_message(CHAT_ID, clip(text), disable_notification=quiet)
            return
        except Exception as e:
            log.warning("Message not sent (attempt %d): %s", attempt + 1, e)
            time.sleep(5)


def flush_digest():
    if manager.digest and not in_quiet():
        lines, manager.digest = manager.digest, []
        notify(tr("<b>Summary of quiet hours</b>") + "\n" + "\n".join(esc(l) for l in lines[-60:]), "alert")


def reply(message, text, kb=None):
    try:
        bot.reply_to(message, clip(text), reply_markup=kb)
    except Exception as e:
        log.warning("Reply failed: %s", e)


def args_of(message):
    """Command arguments; quotes are supported: /mv "my file.xyz" archive/"""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        return []
    try:
        return shlex.split(parts[1])
    except ValueError:
        return parts[1].split()


def resolve(path, base=None):
    return os.path.abspath(os.path.join(base or manager.work_dir, os.path.expanduser(path)))


def tail_bytes(path, nbytes=65536):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        return f.read()


def orca_finished_ok(out_path):
    try:
        return OK_MARK in tail_bytes(out_path)
    except OSError:
        return False


def out_path_for(run_dir, inp_name):
    return os.path.join(run_dir, inp_name[:-4] + ".out")


def inp_job_types(inp_path):
    """Job types in an .inp: {'opt', 'freq', 'ts'}."""
    try:
        with open(inp_path, encoding="utf-8", errors="ignore") as f:
            kw = " ".join(l for l in f if l.lstrip().startswith("!")).lower()
    except OSError:
        return set()
    kinds = set()
    if re.search(r"\b(opt|copt|zopt|tightopt|looseopt|verytightopt|optts|scanTS)\b", kw, re.I):
        kinds.add("opt")
    if re.search(r"\b(freq|numfreq|anfreq)\b", kw):
        kinds.add("freq")
    if re.search(r"\boptts\b", kw):
        kinds.add("ts")
    return kinds


def user_ok(chat_id, user):
    """Commands are accepted only from the configured chat and only from allowed people.
    Private chat: the chat id is the user id. Group: ORCA_BOT_USERS is required;
    without it the group is ignored (otherwise any member could control the machine)."""
    if not CHAT_ID or chat_id != CHAT_ID:
        return False
    uid = getattr(user, "id", None)
    if ALLOWED_USERS:
        return uid in ALLOWED_USERS
    return CHAT_ID > 0 and uid == CHAT_ID


def is_auth(message):
    return user_ok(message.chat.id, message.from_user)


def is_auth_call(call, *prefixes):
    return bool(call.message) and user_ok(call.message.chat.id, call.from_user) \
        and call.data.startswith(prefixes)


# ============================================================
# PARSING ORCA OUTPUT (incremental: reads only what was appended)
# ============================================================
class OutParser:
    CONV_KEYS = ("Energy change", "RMS gradient", "MAX gradient", "RMS step", "MAX step")

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.offset = 0
        self.buf = b""
        self.reset()

    def reset(self):
        self.cycle = 0
        self.energies = []
        self.conv = {}
        self.opt_converged = False
        self.opt_maxcycles = False
        self.scf_failed = False
        self.imag = None          # None: no frequencies yet; otherwise the number of imaginary modes
        self.imag_freqs = []      # imaginary frequencies, cm⁻¹ (negative)
        self.gibbs = None
        self.normal = False
        self.stage = ""
        self.errors = []

    def update(self):
        with self.lock:
            try:
                size = os.path.getsize(self.path)
            except OSError:
                return self
            if size < self.offset:          # the file was rewritten
                self.offset, self.buf = 0, b""
                self.reset()
            if size == self.offset:
                return self
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                while True:
                    chunk = f.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    lines = (self.buf + chunk).split(b"\n")
                    self.buf = lines.pop()
                    for raw in lines:
                        self.feed(raw.decode("utf-8", "ignore"))
                self.offset = f.tell()
        return self

    def feed(self, line):
        if "FINAL SINGLE POINT ENERGY" in line:
            try:
                self.energies.append(float(line.split()[-1]))
            except ValueError:
                pass
            return
        s = line.strip()
        if s.startswith(self.CONV_KEYS):
            parts = s.split()
            try:
                self.conv[" ".join(parts[:2])] = (float(parts[2]), parts[-1] == "YES")
            except (ValueError, IndexError):
                pass
        elif "GEOMETRY OPTIMIZATION CYCLE" in line:
            m = re.search(r"CYCLE\s+(\d+)", line)
            if m:
                self.cycle = int(m.group(1))
                self.stage = "opt"
        elif "THE OPTIMIZATION HAS CONVERGED" in line:
            self.opt_converged = True
        elif "did not converge but reached the maximum number" in line:
            self.opt_maxcycles = True
        elif "SCF NOT CONVERGED" in line or "wavefunction IS NOT CONVERGED" in line:
            self.scf_failed = True
        elif "ORCA SCF HESSIAN" in line or "NUMERICAL FREQUENCIES" in line:
            self.stage = "freq"
        elif "VIBRATIONAL FREQUENCIES" in line:
            self.imag = 0
            self.imag_freqs = []
        elif "***imaginary mode***" in line:
            self.imag = (self.imag or 0) + 1
            m = re.search(r"(-?\d+\.\d+)\s*cm", line)
            if m:
                self.imag_freqs.append(float(m.group(1)))
        elif "Final Gibbs free energy" in line:
            m = re.search(r"(-?\d+\.\d+)\s*Eh", line)
            if m:
                self.gibbs = float(m.group(1))
        elif "ORCA TERMINATED NORMALLY" in line:
            self.normal = True
        elif "error termination" in line or "aborting the run" in line:
            if len(self.errors) < 5:
                self.errors.append(s)

    @property
    def energy(self):
        return self.energies[-1] if self.energies else None


_parsers = {}
_parsers_lock = threading.Lock()


def parser_for(path):
    with _parsers_lock:
        p = _parsers.get(path)
        if p is None:
            p = _parsers[path] = OutParser(path)
    return p.update()


def forget_parser(path):
    with _parsers_lock:
        _parsers.pop(path, None)


def progress_lines(p):
    lines = []
    if p.stage == "freq":
        lines.append(tr("Stage: frequencies"))
    elif p.cycle:
        lines.append(tr("Optimisation: cycle {n}", n=p.cycle))
    if p.energy is not None:
        line = f"E = {p.energy:.6f} Eh"
        if len(p.energies) >= 2:
            line += f" (Δ {(p.energy - p.energies[-2]) * HARTREE_KCAL:+.3f} {tr('kcal/mol')})"
        lines.append(line)
    labels = {"Energy change": "ΔE", "RMS gradient": "RMS grad", "MAX gradient": "MAX grad",
              "RMS step": "RMS step", "MAX step": "MAX step"}
    conv = [f"{'✓' if ok else '·'} {labels[k]} {v:.1e}" for k, (v, ok) in p.conv.items() if k in labels]
    if conv:
        lines.append(code(" | ".join(conv[:3])))
        if len(conv) > 3:
            lines.append(code(" | ".join(conv[3:])))
    return lines


# ============================================================
# MACHINE RESOURCES (no external libraries)
# ============================================================
def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _proc_ticks():
    """{pid: (name, user+system ticks)} for all processes."""
    out = {}
    for st in glob.glob("/proc/[0-9]*/stat"):
        s = _read(st)
        if not s:
            continue
        try:
            head, tail = s.rsplit(")", 1)
            f = tail.split()
            out[int(head.split("(", 1)[0])] = (head.split("(", 1)[1], int(f[11]) + int(f[12]))
        except (ValueError, IndexError):
            pass
    return out


def _cpu_total():
    vals = list(map(int, _read("/proc/stat").split("\n")[0].split()[1:]))
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
    return idle, sum(vals)


def cpu_sample(interval=1.0):
    """CPU load (as in top/glances) and per-process CPU % over `interval` seconds.
    Per-process % is relative to one core (100% = one fully busy core)."""
    try:
        i1, t1 = _cpu_total()
        p1 = _proc_ticks()
        time.sleep(interval)
        i2, t2 = _cpu_total()
        p2 = _proc_ticks()
    except Exception:
        return None, []
    dt = max(1, t2 - t1)
    ncpu = os.cpu_count() or 1
    total = 100.0 * (1 - (i2 - i1) / dt)
    procs = []
    for pid, (name, ticks) in p2.items():
        if pid in p1 and p1[pid][0] == name:
            pct = (ticks - p1[pid][1]) / (dt / ncpu) * 100
            if pct > 0.5:
                procs.append((pct, name, pid))
    procs.sort(reverse=True)
    return total, procs


def cpu_usage(interval=1.0):
    return cpu_sample(interval)[0]


def cpu_temp_info(root="/sys/class/hwmon"):
    """(°C, sensor name) of the CPU.
    1) k10temp Tctl/Tdie (AMD), coretemp Package (Intel), zenpower;
    2) otherwise amdgpu edge: on an APU (integrated graphics) it is the same die;
    3) as a last resort acpitz, the ACPI sensor; on laptops it often reports a constant value."""
    prefer = ("tdie", "tctl", "package id 0", "cpu")
    found = {}
    for name_file in sorted(glob.glob(os.path.join(root, "hwmon*", "name"))):
        name = _read(name_file)
        if name not in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "amdgpu", "acpitz"):
            continue
        d = os.path.dirname(name_file)
        sensors = []
        for t in sorted(glob.glob(os.path.join(d, "temp*_input"))):
            v = _read(t)
            if v and v.lstrip("-").isdigit():
                sensors.append(((_read(t.replace("_input", "_label")) or name), int(v) / 1000))
        if sensors and name not in found:
            found[name] = sensors
    for name in ("k10temp", "coretemp", "zenpower", "cpu_thermal"):
        if name in found:
            for want in prefer:
                for label, val in found[name]:
                    if label.lower().startswith(want):
                        return val, f"{name} {label}"
            label, val = max(found[name], key=lambda x: x[1])
            return val, f"{name} {label}"
    if "amdgpu" in found:
        label, val = next((x for x in found["amdgpu"] if x[0].lower() == "edge"), found["amdgpu"][0])
        return val, f"amdgpu {label} — " + tr("integrated GPU, no k10temp sensor")
    if "acpitz" in found:
        return found["acpitz"][0][1], "acpitz — " + tr("ACPI sensor, may be inaccurate; load k10temp")
    return None, ""


def cpu_temp():
    return cpu_temp_info()[0]


def cpu_freq():
    """(average current, maximum) frequency, GHz."""
    cur = [int(v) for v in (_read(p) for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))
           if v and v.isdigit()]
    mx = [int(v) for v in (_read(p) for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"))
          if v and v.isdigit()]
    if not cur:
        return None, None
    return sum(cur) / len(cur) / 1e6, (max(mx) / 1e6 if mx else None)


def mem_info():
    info = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, _, v = line.partition(":")
        try:
            info[k] = int(v.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    return info


def power_info():
    """(on mains?, charge %, battery status); None if not a laptop."""
    on_ac, cap, status = None, None, None
    for d in glob.glob("/sys/class/power_supply/*"):
        t = _read(os.path.join(d, "type"))
        if t == "Mains":
            on_ac = _read(os.path.join(d, "online")) == "1"
        elif t == "Battery":
            c = _read(os.path.join(d, "capacity"))
            cap = int(c) if c and c.isdigit() else cap
            status = _read(os.path.join(d, "status"))
    return on_ac, cap, status


def orca_proc_count():
    n = 0
    for comm in glob.glob("/proc/[0-9]*/comm"):
        c = _read(comm)
        if c and c.startswith("orca"):
            n += 1
    return n


def inp_resources(inp_path):
    """(nprocs, maxcore) from an .inp: %pal nprocs N / ! PALn and %maxcore."""
    try:
        with open(inp_path, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return None, None
    n = re.search(r"%pal\b.*?\bnprocs\s+(\d+)", text, re.I | re.S) or re.search(r"^\s*!.*\bPAL(\d+)\b", text, re.I | re.M)
    m = re.search(r"%maxcore\s+(\d+)", text, re.I)
    return (int(n.group(1)) if n else 1), (int(m.group(1)) if m else None)


def resource_warnings(nprocs, maxcore, what):
    """Warnings about cores and memory for nprocs × maxcore."""
    warns = []
    phys = physical_cores()
    if nprocs > phys:
        warns.append(tr("{what}: {n} processes but only {phys} physical cores. Hyper-threads only slow "
                        "ORCA down; use nprocs {phys}", what=what, n=nprocs, phys=phys))
    total = mem_info().get("MemTotal", 0)
    if maxcore and total and nprocs * maxcore * 1024**2 > 0.85 * total:
        warns.append(tr("{what}: {n} × {mc} MB = {need} with {total} RAM; the job will swap. "
                        "Reduce maxcore to {fix}", what=what, n=nprocs, mc=maxcore,
                        need=fmt_size(nprocs * maxcore * 1024**2), total=fmt_size(total),
                        fix=int(total * 0.75 / nprocs / 1024**2) // 100 * 100))
    return warns


def env_problems():
    """What prevents jobs from running on this computer."""
    probs = []
    if not looks_like_orca(ORCA_PATH):
        probs.append(tr("ORCA not found; set its path in the settings (ORCA_PATH)"))
    if int(manager.settings.get("nprocs") or 1) > 1 and not shutil.which("mpirun"):
        probs.append(tr("mpirun (OpenMPI) not found; parallel jobs will fail. Install OpenMPI or use /set nprocs 1"))
    return probs


def sys_text():
    total_cpu, procs = cpu_sample(1.0)
    ncpu = os.cpu_count() or 1
    phys = physical_cores()
    s = manager.settings
    lines = [tr("<b>System — {machine}</b>", machine=esc(MACHINE)), f"ORCA: {code(ORCA_PATH or '—')}"]
    lines += [f"⚠️ {esc(p)}" for p in env_problems()]

    # --- CPU
    la = os.getloadavg()
    lines.append("\n" + tr("<b>CPU</b>: {phys} cores / {ncpu} threads", phys=phys, ncpu=ncpu))
    if total_cpu is not None:
        lines.append(tr("Load: {pct}% (1 s average), load average {la}", pct=f"{total_cpu:.0f}",
                        la=f"{la[0]:.1f} / {la[1]:.1f} / {la[2]:.1f}"))
    cur, mx = cpu_freq()
    t, tlabel = cpu_temp_info()
    if cur:
        lines.append(tr("Frequency: {f} GHz", f=f"{cur:.2f}" + (f" / {mx:.2f}" if mx else "")))
    if t is not None:
        lines.append(tr("Temperature: {t} °C", t=f"{t:.0f}") + f" <i>({esc(tlabel)})</i>")
    if t is not None and t >= 90 and cur and mx and cur < 0.75 * mx:
        lines.append("⚠️ " + tr("Thermal throttling likely: the clock is reduced and jobs run slower"))

    # --- ORCA and other CPU consumers
    orca = [p for p in procs if p[1].startswith("orca")]
    others = [p for p in procs if not p[1].startswith("orca") and p[0] >= 20]
    lines.append("\n<b>ORCA</b>")
    cur_res = None
    if manager.is_running and manager.current and manager.run_dir:
        n, mc = inp_resources(os.path.join(manager.run_dir, manager.current["name"]))
        cur_res = (n, mc)
        lines.append(tr("Current job {name}: {n} × {mc} MB (from .inp)", name=code(manager.current['name']),
                        n=n, mc=mc or "?"))
        lines += [f"⚠️ {esc(w)}" for w in resource_warnings(n, mc, tr("current .inp"))]
    workers = [p for p in orca if p[0] >= 5]
    if workers:
        avg = sum(p[0] for p in workers) / len(workers)
        lines.append(tr("Active ORCA processes: {n}, {avg}% CPU each on average", n=len(workers), avg=f"{avg:.0f}"))
        if avg < 80 and (others or (total_cpu or 0) > 90):
            lines.append("⚠️ " + tr("ORCA processes get less than a full core: other programs compete for the CPU"))
    else:
        lines.append(tr("ORCA processes: {n} (idle)", n=orca_proc_count()))
    lines.append(tr("For new inputs (/gen): {n} × {mc} MB", n=s['nprocs'], mc=s['maxcore']))
    if cur_res != (int(s["nprocs"]), int(s["maxcore"])):
        lines += [f"⚠️ {esc(w)}" for w in resource_warnings(int(s["nprocs"]), int(s["maxcore"]), tr("/gen settings"))]
    if others:
        lines.append(tr("Other programs using the CPU:"))
        for pct, name, pid in others[:6]:
            lines.append(f"  • {code(name)} — {pct:.0f}% (pid {pid})")

    # --- memory, disk, power
    m = mem_info()
    if "MemTotal" in m:
        used = m["MemTotal"] - m.get("MemAvailable", 0)
        swap = m.get("SwapTotal", 0) - m.get("SwapFree", 0)
        lines.append("\n" + tr("<b>Memory</b>: {used} / {total} ({pct}%), swap {swap}", used=fmt_size(used),
                                total=fmt_size(m['MemTotal']), pct=f"{100 * used / m['MemTotal']:.0f}",
                                swap=fmt_size(swap)))
        if swap > 1024**3 and manager.is_running:
            lines.append("⚠️ " + tr("Swap is in use; if it holds ORCA memory, the job will slow down considerably"))
    try:
        du = shutil.disk_usage(manager.run_dir or manager.work_dir)
        lines.append(tr("Disk: {free} free of {total}", free=fmt_size(du.free), total=fmt_size(du.total)))
    except OSError:
        pass
    ac, cap, st = power_info()
    if ac is not None or cap is not None:
        src = tr("mains") if ac else tr("battery")
        lines.append(tr("Power: {src}", src=src) + (tr(", charge {cap}%", cap=cap) if cap is not None else ""))
    return "\n".join(lines)


# ============================================================
# MOLECULE RENDERING
# ============================================================
COV_R = {"H": .31, "B": .84, "C": .76, "N": .71, "O": .66, "F": .57, "Si": 1.11, "P": 1.07, "S": 1.05,
         "Cl": 1.02, "Br": 1.20, "I": 1.39, "Li": 1.28, "Na": 1.66, "Mg": 1.41, "Al": 1.21, "K": 2.03,
         "Ca": 1.76, "Fe": 1.32, "Co": 1.26, "Ni": 1.24, "Cu": 1.32, "Zn": 1.22, "Pd": 1.39, "Pt": 1.36}
CPK = {"H": "#e8e8e8", "C": "#404040", "N": "#3050f8", "O": "#ff0d0d", "F": "#90e050", "Cl": "#1ff01f",
       "Br": "#a62929", "I": "#940094", "S": "#e6c619", "P": "#ff8000", "B": "#ffb5b5", "Si": "#f0c8a0"}


def read_xyz_atoms(path):
    """First frame of an .xyz → [(element, x, y, z)], with format checks."""
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    try:
        natoms = int(lines[0].split()[0])
    except (IndexError, ValueError):
        raise ValueError(tr("the first line does not contain the number of atoms"))
    atoms = []
    for l in lines[2:2 + natoms]:
        parts = l.split()
        try:
            atoms.append((parts[0], float(parts[1]), float(parts[2]), float(parts[3])))
        except (IndexError, ValueError):
            raise ValueError(tr("malformed line: {line}", line=repr(l.strip())))
    if len(atoms) < natoms:
        raise ValueError(tr("expected {n} atoms, found {m}", n=natoms, m=len(atoms)))
    return atoms


def xyz_block(atoms):
    return "\n".join(f"{el:<2s} {x:14.8f} {y:14.8f} {z:14.8f}" for el, x, y, z in atoms)


def render_molecule(xyz_path, title="", figsize=5.0, dpi=110):
    """PNG (bytes) of a ball-and-stick model, or None without matplotlib.
    The molecule is rotated to its principal axes (the flattest axis points at the viewer)."""
    try:
        import numpy as np
        from matplotlib.figure import Figure
        import mpl_toolkits.mplot3d  # noqa: F401  (registers the 3d projection)
    except Exception:
        return None
    try:
        atoms = read_xyz_atoms(xyz_path)
    except Exception:
        return None
    if not atoms or len(atoms) > 400:
        return None
    el = [a[0].capitalize() for a in atoms]
    xyz = np.array([a[1:] for a in atoms], dtype=float)
    xyz -= xyz.mean(axis=0)
    if len(atoms) > 2:   # principal axes: x the longest, z the shortest
        _, _, vt = np.linalg.svd(xyz, full_matrices=False)
        xyz = xyz @ vt.T
    rad = np.array([COV_R.get(e, 1.0) for e in el])

    fig = Figure(figsize=(figsize, figsize), dpi=dpi)
    fig.subplots_adjust(left=0, right=1, bottom=0, top=0.93 if title else 1)
    ax = fig.add_subplot(projection="3d")
    try:
        ax.set_proj_type("ortho")
    except Exception:
        pass
    ax.view_init(elev=72, azim=-90)
    n = len(atoms)
    for i in range(n):
        for j in range(i + 1, n):
            if np.linalg.norm(xyz[i] - xyz[j]) < 1.2 * (rad[i] + rad[j]):
                ax.plot(*zip(xyz[i], xyz[j]), color="#8a939e", lw=2.2, solid_capstyle="round")
    span = max(float(np.abs(xyz).max()), 1.0) + 0.6
    size = (rad * 1500 / span) ** 1.0 * (figsize / 5.0) ** 2 * 1.4
    ax.scatter(xyz[:, 0], xyz[:, 1], xyz[:, 2], c=[CPK.get(e, "#c88fd6") for e in el], s=size,
               edgecolors="#2b2f36", linewidths=0.6, depthshade=False, alpha=1.0)
    for setlim in (ax.set_xlim, ax.set_ylim, ax.set_zlim):
        setlim(-span, span)
    try:
        ax.set_box_aspect((1, 1, 1), zoom=1.5)
    except TypeError:   # matplotlib < 3.7
        ax.set_box_aspect((1, 1, 1))
    ax.set_axis_off()
    if title:
        fig.suptitle(title, fontsize=10, color="#16202c")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    return buf.getvalue()


def send_geometry(run_dir, name, caption):
    """After an optimisation: rendering + .xyz (if enabled and not in quiet hours)."""
    if not manager.settings.get("autoxyz") or in_quiet():
        return
    xyz = os.path.join(run_dir, name[:-4] + ".xyz")
    if not os.path.isfile(xyz):
        return
    try:
        if manager.settings.get("pic"):
            png = render_molecule(xyz, name[:-4])
            if png:
                bot.send_photo(CHAT_ID, io.BytesIO(png), caption=caption)
                caption = None
        with open(xyz, "rb") as f:
            bot.send_document(CHAT_ID, f, caption=caption, visible_file_name=os.path.basename(xyz))
    except Exception as e:
        log.warning("Geometry not sent: %s", e)


# ============================================================
# ORCA PROCESS
# ============================================================
class RunningProc:
    """A process we started, or one re-attached after a bot restart."""

    def __init__(self, pid, popen=None):
        self.pid = pid
        self.popen = popen

    def alive(self):
        if self.popen is not None:
            return self.popen.poll() is None
        stat = _read(f"/proc/{self.pid}/stat")
        return bool(stat) and stat.rsplit(")", 1)[-1].split()[0] != "Z"

    def wait(self):
        if self.popen is not None:
            return self.popen.wait()
        while self.alive():
            time.sleep(3)
        return None  # exit code unknown; the .out decides


def pid_is_our_orca(pid, inp_name):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read()
    except OSError:
        return False
    return b"orca" in cmd and inp_name.encode() in cmd


def kill_current():
    """SIGTERM to the whole ORCA process group (mpirun etc.), SIGKILL after 15 s."""
    rp = manager.proc
    if not rp or not rp.alive():
        return
    try:
        os.killpg(rp.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception as e:
        log.error("SIGTERM failed: %s", e)

    def reaper():
        deadline = time.time() + 15
        while rp.alive() and time.time() < deadline:
            time.sleep(0.5)
        if rp.alive():
            try:
                os.killpg(rp.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    threading.Thread(target=reaper, daemon=True).start()


def request_stop(user=True):
    """user=True: /stop (the queue will not resume); False: bot shutdown."""
    if user:
        manager.active = False
    manager.stop_event.set()
    manager.wake_event.set()
    kill_current()
    save_state()


def request_skip():
    if manager.phase in ("rest", "cool"):
        manager.wake_event.set()
        return "⏭ " + tr("Pause cancelled, moving to the next job.")
    if not manager.current:
        return tr("No job is running.")
    manager.skip_current = True
    kill_current()
    return "⏭ " + tr("Aborting {name} and moving to the next job.", name=code(manager.current['name']))


def run_orca(run_dir, inp_name, out_path):
    cmd = [ORCA_PATH, inp_name]
    if ORCA_MPI_ARGS:
        cmd.append(ORCA_MPI_ARGS)
    # ORCA's directory goes into PATH and LD_LIBRARY_PATH: required by shared ORCA 6 builds
    # and by parallel runs on machines where ORCA is not set up in .bashrc.
    env = dict(os.environ)
    orca_dir = os.path.dirname(os.path.realpath(ORCA_PATH))
    env["PATH"] = orca_dir + os.pathsep + env.get("PATH", "")
    libs = [orca_dir] + ([os.path.join(orca_dir, "lib")] if os.path.isdir(os.path.join(orca_dir, "lib")) else [])
    if env.get("LD_LIBRARY_PATH"):
        libs.append(env["LD_LIBRARY_PATH"])
    env["LD_LIBRARY_PATH"] = os.pathsep.join(libs)
    try:
        with open(out_path, "w", encoding="utf-8") as out_f:
            popen = subprocess.Popen(cmd, cwd=run_dir, stdout=out_f, stderr=subprocess.STDOUT,
                                     start_new_session=True, env=env)
            manager.proc = RunningProc(popen.pid, popen)
            save_state()
            if manager.stop_event.is_set() or manager.skip_current:
                kill_current()
            return manager.proc.wait()
    except Exception as e:
        notify("❌ " + tr("Could not start {name}: {err}", name=code(inp_name), err=esc(e)), "alert")
        return -1


# ============================================================
# AUTOMATIC RESTART OF FAILED JOBS
# ============================================================
COORD_RE = re.compile(r"(^\*\s*xyz\s+-?\d+\s+\d+[^\n]*\n)(.*?)(^\s*\*\s*$)", re.M | re.S | re.I)


def next_retry_name(run_dir, name):
    """mol.inp → mol_retry1.inp → mol_retry2.inp … (at most maxretry)."""
    if not manager.settings.get("autoretry"):
        return None
    base = name[:-4]
    m = re.fullmatch(r"(.*)_retry(\d*)", base)
    root, n = (m.group(1), int(m.group(2) or 1)) if m else (base, 0)
    if n >= int(manager.settings.get("maxretry") or 0):
        return None
    new_name = f"{root}_retry{n + 1}.inp"
    return None if os.path.exists(os.path.join(run_dir, new_name)) else new_name


def significant_imag(p):
    cut = float(manager.settings.get("imagcut") or 0)
    return [f for f in p.imag_freqs if abs(f) >= cut]


def read_hess(path):
    """From an ORCA .hess: frequencies, normal modes (rows: 3N coordinates, columns: modes), atoms in Å."""
    with open(path, encoding="utf-8", errors="ignore") as f:
        lines = f.read().splitlines()
    freqs, modes, atoms = [], None, []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s == "$vibrational_frequencies":
            n = int(lines[i + 1].split()[0])
            freqs = [float(lines[i + 2 + k].split()[1]) for k in range(n)]
            i += 2 + n
            continue
        if s == "$normal_modes":
            nr, nc = map(int, lines[i + 1].split()[:2])
            modes = [[0.0] * nc for _ in range(nr)]
            cols = None
            i += 2
            while i < len(lines) and not lines[i].strip().startswith("$"):
                t = lines[i].split()
                if t and t[0].startswith("#"):          # ORCA comments ("# The atoms: ...")
                    t = []
                if t and all(re.fullmatch(r"-?\d+", x) for x in t):
                    cols = [int(x) for x in t]           # a row of mode numbers
                elif t and cols is not None:
                    r = int(t[0])
                    for c, v in zip(cols, t[1:]):
                        modes[r][c] = float(v)
                i += 1
            continue
        if s == "$atoms":
            n = int(lines[i + 1].split()[0])
            for k in range(n):
                t = lines[i + 2 + k].split()
                atoms.append((t[0], *(float(x) * BOHR_A for x in t[2:5])))
            i += 2 + n
            continue
        i += 1
    return freqs, modes, atoms


def displaced_geometry(hess_path):
    """Displaces the geometry along imaginary modes. Returns (atoms, [frequencies]) or raises ValueError."""
    freqs, modes, atoms = read_hess(hess_path)
    cut = float(manager.settings.get("imagcut") or 0)
    imag = [k for k, f in enumerate(freqs) if f < 0 and abs(f) >= cut]
    n3 = 3 * len(atoms)
    if not imag:
        raise ValueError(tr("no imaginary frequencies in the .hess file"))
    if not modes or len(modes) != n3:
        raise ValueError(tr("could not read normal modes from the .hess file"))
    d = [0.0] * n3
    for k in imag:
        vec = [modes[r][k] for r in range(n3)]
        amp = max((vec[3 * a] ** 2 + vec[3 * a + 1] ** 2 + vec[3 * a + 2] ** 2) ** 0.5
                  for a in range(len(atoms))) or 1.0
        d = [x + v / amp for x, v in zip(d, vec)]
    amp = max((d[3 * a] ** 2 + d[3 * a + 1] ** 2 + d[3 * a + 2] ** 2) ** 0.5 for a in range(len(atoms)))
    if amp == 0:
        raise ValueError(tr("zero-length mode"))
    scale = IMAG_STEP / amp
    new_atoms = [(el, x + scale * d[3 * a], y + scale * d[3 * a + 1], z + scale * d[3 * a + 2])
                 for a, (el, x, y, z) in enumerate(atoms)]
    return new_atoms, [freqs[k] for k in imag]


def make_imag_retry(run_dir, name):
    """Restart for imaginary frequencies: the geometry is displaced along the imaginary modes → Opt Freq.
    Returns (new name, reason) or (None, why it failed)."""
    new_name = next_retry_name(run_dir, name)
    if not new_name:
        return None, (tr("restart limit reached (/set maxretry)")
                      if manager.settings.get("autoretry") else tr("autoretry is off"))
    base = name[:-4]
    hess = os.path.join(run_dir, f"{base}.hess")
    if not os.path.isfile(hess):
        return None, tr("{file} not found", file=f"{base}.hess")
    try:
        atoms, ifreqs = displaced_geometry(hess)
        with open(os.path.join(run_dir, name), encoding="utf-8") as f:
            text = f.read()
    except (OSError, ValueError, IndexError) as e:
        return None, str(e)
    if not COORD_RE.search(text):
        return None, tr("the .inp has no * xyz block (xyzfile is not supported)")

    lines = text.split("\n")
    kw_idx = [i for i, l in enumerate(lines) if l.lstrip().startswith("!")]
    kw = " ".join(lines[i] for i in kw_idx).lower()
    extra_blocks = []
    if not re.search(r"\b(opt|copt|zopt|tightopt|looseopt|verytightopt)\b", kw):
        lines[kw_idx[-1]] += " Opt"
    gbw = f"{base}.gbw"
    if "moread" not in kw and "%moinp" not in text.lower() and os.path.exists(os.path.join(run_dir, gbw)):
        lines[kw_idx[-1]] += " MORead"
        extra_blocks.append(f'%moinp "{gbw}"\n')
    lines = lines[:kw_idx[-1] + 1] + [""] + extra_blocks + lines[kw_idx[-1] + 1:]
    new_text = COORD_RE.sub(lambda m: m.group(1) + xyz_block(atoms) + "\n" + m.group(3),
                            "\n".join(lines), count=1)
    with open(os.path.join(run_dir, new_name), "w", encoding="utf-8") as f:
        f.write(new_text)
    fs = ", ".join(f"{f:.0f}" for f in ifreqs)
    return new_name, tr("imaginary frequencies {fs} cm⁻¹ → displaced {step} Å along the mode, Opt Freq",
                        fs=fs, step=IMAG_STEP)


def make_retry(run_dir, name, p):
    """Creates <name>_retryN.inp with fixes. Returns (name, reason) or None."""
    base = name[:-4]
    new_name = next_retry_name(run_dir, name)
    if not new_name:
        return None
    try:
        with open(os.path.join(run_dir, name), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None

    lines = text.split("\n")
    last_kw = max((i for i, l in enumerate(lines) if l.lstrip().startswith("!")), default=-1)
    if last_kw < 0:
        return None
    reasons, blocks = [], []
    low = text.lower()

    if p.scf_failed:
        if "slowconv" not in low and "veryslowconv" not in low:
            lines[last_kw] += " SlowConv"
        if "%scf" not in low:
            blocks.append("%scf\n   MaxIter 500\nend")
        reasons.append(tr("SCF not converged → SlowConv, MaxIter 500"))
    elif p.opt_maxcycles:
        if "%geom" not in low:
            blocks.append("%geom\n   MaxIter 300\nend")
        reasons.append(tr("optimisation cycles exhausted → MaxIter 300"))
        gbw = f"{base}.gbw"
        if "moread" not in low and os.path.exists(os.path.join(run_dir, gbw)):
            lines[last_kw] += " MORead"
            blocks.append(f'%moinp "{gbw}"')
    else:
        return None

    # continue from the last geometry if the optimisation made some steps
    xyz = os.path.join(run_dir, f"{base}.xyz")
    new_text = "\n".join(lines[:last_kw + 1] + [""] + [b + "\n" for b in blocks] + lines[last_kw + 1:])
    if p.cycle > 1 and os.path.isfile(xyz):
        try:
            coords = xyz_block(read_xyz_atoms(xyz))
            if COORD_RE.search(new_text):
                new_text = COORD_RE.sub(lambda m: m.group(1) + coords + "\n" + m.group(3), new_text, count=1)
                reasons.append(tr("restarted from the geometry of cycle {n}", n=p.cycle))
        except Exception:
            pass

    with open(os.path.join(run_dir, new_name), "w", encoding="utf-8") as f:
        f.write(new_text)
    return new_name, "; ".join(reasons)


# ============================================================
# QUEUE
# ============================================================
def new_entry(name, note=""):
    return {"name": name, "status": "pending", "energy": None, "elapsed": None, "note": note}


def next_pending():
    with manager.lock:
        return next((e for e in manager.entries if e["status"] == "pending"), None)


def pending_needs_calc():
    with manager.lock:
        names = [e["name"] for e in manager.entries if e["status"] == "pending"]
    return [n for n in names if not orca_finished_ok(out_path_for(manager.run_dir, n))]


def check_disk(run_dir):
    try:
        free = shutil.disk_usage(run_dir).free
    except OSError:
        return
    if free < MIN_FREE_GB * 1024**3:
        notify("⚠️ " + tr("Low disk space: {free} free.", free=fmt_size(free)), "alert")


def process_entry(e, adopt_pid=None):
    """Runs one entry. Returns True if a calculation actually ran."""
    run_dir, name = manager.run_dir, e["name"]
    inp_path = os.path.join(run_dir, name)
    out_path = out_path_for(run_dir, name)

    if adopt_pid is None:
        if not os.path.exists(inp_path):
            e.update(status="failed", note=tr("file missing"))
            notify("⚠️ " + tr("{name} is no longer in the folder; skipped.", name=code(name)), "alert")
            return False
        if os.path.exists(out_path):
            if orca_finished_ok(out_path):
                e.update(status="skipped", energy=parser_for(out_path).energy, note=tr("already computed"))
                return False
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            os.rename(out_path, f"{out_path}.unfinished_{stamp}")
        forget_parser(out_path)
        e["started"] = time.time()

    check_disk(run_dir)
    with manager.lock:
        e["status"] = "running"
        manager.current = e
        manager.phase = "calc"
        manager.skip_current = False
        manager.start_time = e.get("started") or time.time()
    total = len(manager.entries)
    idx = manager.entries.index(e) + 1

    if adopt_pid is not None:
        manager.proc = RunningProc(adopt_pid)
        save_state()
        notify("▶️ " + tr("Re-attached to running job {name} ({i}/{n})", name=code(name), i=idx, n=total), "alert")
        status = manager.proc.wait()
    else:
        save_state()
        notify("▶️ " + tr("Started: {name} ({i}/{n})", name=code(name), i=idx, n=total))
        status = run_orca(run_dir, name, out_path)
    manager.proc = None

    elapsed = time.time() - manager.start_time
    e["elapsed"] = elapsed
    p = parser_for(out_path)

    if manager.stop_event.is_set():
        e["status"] = "pending"
        if not manager.shutting_down:
            notify("⚠️ " + tr("Queue stopped at {name}.", name=code(name)), "alert")
        return True

    if manager.skip_current:
        manager.skip_current = False
        e.update(status="cancelled", note=tr("aborted by user"))
        notify("⏭ " + tr("Aborted by user: {name}", name=code(name)) + "\n" +
               tr("Wall time: {t}", t=fmt_dur(elapsed)), "result", short=f"⏭ {name}")
        return True

    kinds = inp_job_types(inp_path)
    if status in (0, None) and orca_finished_ok(out_path):
        e.update(status="done", energy=p.energy)
        msg = "✅ " + tr("Finished: {name}", name=code(name)) + "\n" + tr("Wall time: {t}", t=fmt_dur(elapsed))
        short = f"✅ {name}"
        if p.energy is not None:
            msg += f"\nE = {code(f'{p.energy:.8f}')} Eh"
            short += f"  E={p.energy:.6f}"
        if p.gibbs is not None:
            msg += f"\nG = {code(f'{p.gibbs:.8f}')} Eh"
        if "opt" in kinds:
            msg += "\n" + tr("Optimisation cycles: {n}", n=p.cycle)
            if not p.opt_converged:
                msg += "\n⚠️ " + tr("Optimisation did NOT converge; check the .out file")
                short += "  ⚠️" + tr("not converged")
        if p.imag is not None:          # frequencies were computed
            sig = significant_imag(p)
            fs = ", ".join(f"{f:.1f}" for f in sig)
            small = len(p.imag_freqs) - len(sig)
            if "ts" in kinds:
                if len(sig) == 1:
                    msg += "\n✓ " + tr("One imaginary frequency ({fs} cm⁻¹), as expected for a TS", fs=fs)
                elif not sig:
                    msg += "\n⚠️ " + tr("No imaginary frequency: this is not a transition state")
                    short += "  ⚠️" + tr("TS without imaginary mode")
                    e["note"] = tr("TS without imaginary frequency")
                else:
                    msg += "\n⚠️ " + tr("{n} imaginary frequencies ({fs} cm⁻¹); a TS must have exactly one",
                                         n=len(sig), fs=fs)
                    short += "  ⚠️" + tr("imaginary: {n}", n=len(sig))
                    e["note"] = tr("imaginary frequencies: {n}", n=len(sig))
            elif sig:
                msg += "\n⚠️ " + tr("{n} imaginary frequencies ({fs} cm⁻¹): not a minimum", n=len(sig), fs=fs)
                short += "  ⚠️" + tr("imaginary: {n}", n=len(sig))
                new_name, reason = make_imag_retry(run_dir, name)
                if new_name:
                    with manager.lock:
                        manager.entries.append(new_entry(new_name, note=reason))
                    msg += "\n🔁 " + tr("Restart: {name}", name=code(new_name)) + f"\n{esc(reason)}"
                    short += " → 🔁"
                    e["note"] = tr("imaginary frequencies → {name}", name=new_name)
                else:
                    msg += "\n" + tr("No restart created: {why}", why=esc(reason))
                    e["note"] = tr("imaginary frequencies: {n}", n=len(sig))
            else:
                msg += "\n✓ " + tr("No imaginary frequencies")
                if small:
                    msg += " " + tr("({n} below {cut} cm⁻¹ ignored)", n=small, cut=manager.settings['imagcut'])
        notify(msg, "result", short=short)
        if "opt" in kinds:
            send_geometry(run_dir, name, f"{name[:-4]}" + (f"  E = {p.energy:.6f} Eh" if p.energy else ""))
    else:
        e["status"] = "failed"
        why = tr("exit code {code}", code=status) if status not in (0, None) else tr("no normal termination")
        if p.scf_failed:
            why = tr("SCF not converged")
        elif p.opt_maxcycles:
            why = tr("optimisation cycles exhausted")
        e["note"] = why
        msg = ("❌ " + tr("Failed ({why}): {name}", why=why, name=code(name)) + "\n" +
               tr("Wall time: {t}", t=fmt_dur(elapsed)))
        try:
            tail = tail_bytes(out_path, 8192).decode("utf-8", "ignore").rstrip().splitlines()[-8:]
            msg += f"\n<pre>{esc(chr(10).join(tail)[-1500:])}</pre>"
        except OSError:
            pass
        retry = make_retry(run_dir, name, p)
        if retry:
            new_name, reason = retry
            with manager.lock:
                manager.entries.append(new_entry(new_name, note=reason))
            msg += "\n🔁 " + tr("Restart: {name}", name=code(new_name)) + f"\n{esc(reason)}"
        notify(msg, "result", short=f"❌ {name} ({why})" + (" → 🔁" if retry else ""))
    return True


def rest_between():
    s = manager.settings
    manager.wake_event.clear()
    rest = float(s.get("rest") or 0) * 60
    left = len(pending_needs_calc())
    if rest > 0:
        manager.phase = "rest"
        manager.rest_until = time.time() + rest
        notify("⏸ " + tr("Pause {t} ({n} jobs left). /skip ends the pause", t=fmt_dur(rest), n=left))
        manager.wake_event.wait(rest)
    cool = int(s.get("cool") or 0)
    if cool and not manager.stop_event.is_set() and not manager.wake_event.is_set():
        t = cpu_temp()
        if t is not None and t > cool:
            manager.phase = "cool"
            manager.rest_until = time.time() + int(s.get("coolmax") or 30) * 60
            notify("🌡 " + tr("CPU at {t} °C, waiting until it cools to {cool} °C", t=f"{t:.0f}", cool=cool))
            while time.time() < manager.rest_until and not manager.wake_event.is_set():
                t = cpu_temp()
                if t is None or t <= cool:
                    break
                manager.wake_event.wait(15)


def worker_loop(adopt=None):
    """adopt = (entry, pid): re-attach to a job that survived a bot restart."""
    manager.queue_start = time.time()
    try:
        while not manager.stop_event.is_set():
            if adopt:
                e, pid = adopt
                adopt = None
                ran = process_entry(e, adopt_pid=pid)
            else:
                e = next_pending()
                if e is None:
                    break
                ran = process_entry(e)
            with manager.lock:
                manager.current = None
            save_state()
            if ran and pending_needs_calc() and not manager.stop_event.is_set():
                rest_between()

        if not manager.stop_event.is_set():
            manager.active = False
            with manager.lock:
                es = list(manager.entries)
            cnt = {k: sum(1 for x in es if x["status"] == k) for k in STATUS_ICON}
            failed = [x["name"] for x in es if x["status"] == "failed"]
            text = ("🏁 " + tr("<b>Queue finished</b>") + "\n\n" +
                    "✅ " + tr("Completed: {n}", n=cnt['done']) + "\n" +
                    "⏩ " + tr("Already computed: {n}", n=cnt['skipped']) + "\n" +
                    "❌ " + tr("Failed: {n}", n=cnt['failed']))
            if failed:
                text += "\n" + "\n".join(f"  • {code(f)}" for f in failed[:20])
            if cnt["cancelled"]:
                text += "\n⏭ " + tr("Aborted by user: {n}", n=cnt['cancelled'])
            text += ("\n" + tr("Total time: {t}", t=fmt_dur(time.time() - manager.queue_start)) +
                     "\n\n" + tr("/results shows the energy table"))
            notify(text, "alert")
    except Exception as ex:
        log.exception("Queue error")
        notify("❌ " + tr("The queue stopped with an error: {err}", err=esc(ex)), "alert")
    finally:
        with manager.lock:
            manager.is_running = False
            manager.current = None
            manager.proc = None
            manager.phase = ""
        save_state()


def start_worker(adopt=None):
    with manager.lock:
        if manager.is_running:
            return False
        manager.stop_event.clear()
        manager.wake_event.clear()
        manager.skip_current = False
        manager.active = True
        manager.is_running = True
    save_state()
    threading.Thread(target=worker_loop, args=(adopt,), daemon=True).start()
    return True


def queue_eta():
    with manager.lock:
        done = [e["elapsed"] for e in manager.entries if e["status"] == "done" and e.get("elapsed")]
    if not done:
        return None
    avg = sum(done) / len(done)
    left = len(pending_needs_calc())
    cur = max(0, avg - (time.time() - manager.start_time)) if manager.phase == "calc" else 0
    rest = float(manager.settings.get("rest") or 0) * 60 * left
    return cur + avg * left + rest


# ============================================================
# TEXTS FOR COMMANDS AND BUTTONS
# ============================================================
def status_text():
    with manager.lock:
        es = list(manager.entries)
    pend = sum(1 for e in es if e["status"] == "pending")
    if not manager.is_running:
        s = tr("The queue is not running.")
        if pend and manager.run_dir:
            s += "\n" + tr("{n} jobs are waiting in {dir}; /run resumes.", n=pend, dir=code(manager.run_dir))
        return s
    now = time.time()
    cnt = {k: sum(1 for e in es if e["status"] == k) for k in STATUS_ICON}
    lines = [tr("<b>Queue status — {machine}</b>", machine=esc(MACHINE)),
             tr("Folder: {dir}", dir=code(manager.run_dir))]
    if manager.phase == "rest":
        lines.append("⏸ " + tr("Pause, {t} left", t=fmt_dur(manager.rest_until - now)))
    elif manager.phase == "cool":
        t = cpu_temp()
        lines.append("🌡 " + (tr("Waiting for the CPU to cool ({t} °C → {cool} °C)", t=f"{t:.0f}",
                                 cool=manager.settings['cool']) if t else tr("Cooling down")))
    elif manager.current:
        idx = es.index(manager.current) + 1 if manager.current in es else "?"
        lines.append("▶️ " + tr("{name} ({i}/{n}), running for {t}", name=code(manager.current['name']), i=idx,
                                n=len(es), t=fmt_dur(now - manager.start_time)))
        if manager.current_out:
            lines += progress_lines(parser_for(manager.current_out))
    lines.append(tr("Completed {d} · skipped {s} · failed {f} · pending {p}",
                    d=cnt['done'], s=cnt['skipped'], f=cnt['failed'], p=pend))
    lines.append(tr("Queue running for {t}", t=fmt_dur(now - manager.queue_start)))
    eta = queue_eta()
    if eta:
        lines.append(tr("Estimated time left: ≈ {t}", t=fmt_dur(eta)))
    if in_quiet():
        lines.append("🌙 " + tr("Quiet hours"))
    return "\n".join(lines)


def queue_text():
    with manager.lock:
        es = list(manager.entries)
    if not es:
        return tr("The queue is empty. /run builds it from the .inp files in the current folder.")
    lines = [tr("<b>Queue</b> ({dir})", dir=code(manager.run_dir))]
    for i, e in enumerate(es[:60], 1):
        line = f"{i}. {STATUS_ICON.get(e['status'], '?')} {code(e['name'])}"
        if e.get("energy") is not None:
            line += f" <i>{e['energy']:.6f}</i>"
        if e.get("elapsed") and e["status"] in ("done", "failed", "cancelled"):
            line += f" · {fmt_dur(e['elapsed'])}"
        if e.get("note") and e["status"] != "done":
            line += f"\n     <i>{esc(e['note'])}</i>"
        lines.append(line)
    if len(es) > 60:
        lines.append(tr("…and {n} more", n=len(es) - 60))
    lines.append("\n" + tr("/queue add|rm|top|mv|clear to edit"))
    return "\n".join(lines)


def tail_text(path, n=20):
    try:
        lines = tail_bytes(path, 32768).decode("utf-8", "ignore").rstrip().splitlines()[-n:]
    except OSError as e:
        return f"❌ {esc(e)}"
    body = "\n".join(lines)[-3500:]
    return f"{code(os.path.basename(path))}\n<pre>{esc(body) or tr('(empty)')}</pre>"


def collect_results(d):
    rows = []
    for out in sorted(glob.glob(os.path.join(d, "*.out"))):
        p = parser_for(out)
        running = manager.is_running and out == manager.current_out
        rows.append({
            "name": os.path.basename(out)[:-4], "p": p,
            "status": "run" if running else ("ok" if p.normal else "FAIL"),
        })
    ok_e = [r["p"].energy for r in rows if r["p"].energy is not None and r["status"] == "ok"]
    ok_g = [r["p"].gibbs for r in rows if r["p"].gibbs is not None]
    emin = min(ok_e) if ok_e else None
    gmin = min(ok_g) if ok_g else None
    for r in rows:
        p = r["p"]
        ok = r["status"] == "ok"
        r["dE"] = (p.energy - emin) * HARTREE_KCAL if ok and emin is not None and p.energy is not None else None
        r["dG"] = (p.gibbs - gmin) * HARTREE_KCAL if ok and gmin is not None and p.gibbs is not None else None
        flags = []
        if r["status"] != "ok":
            flags.append(r["status"])
        if p.cycle and not p.opt_converged and r["status"] == "ok":
            flags.append("!opt")
        n_imag = len(significant_imag(p))
        is_ts = "ts" in inp_job_types(os.path.join(d, r["name"] + ".inp"))
        if is_ts and p.imag is not None:
            flags.append("TS✓" if n_imag == 1 else f"TS:i{n_imag}")
        elif n_imag:
            flags.append(f"i{n_imag}")
        r["flags"] = " ".join(flags)
    return rows


def results_text(d, sort_energy=False):
    rows = collect_results(d)
    if not rows:
        return tr("No .out files in {dir}.", dir=code(d))
    if sort_energy:
        rows.sort(key=lambda r: (r["dE"] is None, r["dE"] or 0))
    has_g = any(r["dG"] is not None for r in rows)
    head = f"{tr('file'):<22} {'E, Eh':>14} {'ΔE':>6}" + (f" {'ΔG':>6}" if has_g else "")
    out = [head]
    for r in rows[:60]:
        e = f"{r['p'].energy:14.6f}" if r["p"].energy is not None else f"{'—':>14}"
        de = f"{r['dE']:6.1f}" if r["dE"] is not None else f"{'':>6}"
        nm = r["name"] if len(r["name"]) <= 22 else r["name"][:9] + "…" + r["name"][-12:]
        line = f"{nm:<22} {e} {de}"
        if has_g:
            line += f" {r['dG']:6.1f}" if r["dG"] is not None else f" {'':>6}"
        if r["flags"]:
            line += f" {r['flags']}"
        out.append(line)
    text = (tr("<b>Results</b> {dir}", dir=code(d)) + "\n" +
            tr("ΔE/ΔG in kcal/mol relative to the lowest value (meaningful for isomers)") +
            f"\n<pre>{esc(chr(10).join(out))}</pre>")
    if len(rows) > 60:
        text += "\n" + tr("…and {n} more; the full table: /results csv", n=len(rows) - 60)
    text += "\n" + tr("Flags: !opt not converged, iN N imaginary frequencies, TS✓ TS with one imaginary mode, "
                       "FAIL failed")
    return text


def results_csv(d):
    rows = collect_results(d)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["file", "status", "E_Eh", "dE_kcal", "G_Eh", "dG_kcal", "opt_cycles",
                "opt_converged", "imag_freqs"])
    for r in rows:
        p = r["p"]
        w.writerow([r["name"], r["status"], p.energy, r["dE"] and round(r["dE"], 3), p.gibbs,
                    r["dG"] and round(r["dG"], 3), p.cycle, p.opt_converged if p.cycle else "",
                    "" if p.imag is None else p.imag])
    return buf.getvalue().encode("utf-8-sig")  # BOM so that Excel detects UTF-8


# ============================================================
# BUTTONS
# ============================================================
def btn(text, data):
    return types.InlineKeyboardButton(text, callback_data=data)


def main_kb():
    kb = types.InlineKeyboardMarkup()
    kb.row(btn(tr("Status"), "ui:status"), btn(tr("Queue"), "ui:queue"), btn(tr("Output"), "ui:tail"))
    kb.row(btn(tr("System"), "ui:sys"), btn(tr("Results"), "ui:results"))
    kb.row(btn("⏭ " + tr("Skip"), "ui:skip"), btn("⏹ " + tr("Stop"), "ui:stop"))
    return kb


def confirm_kb(action):
    kb = types.InlineKeyboardMarkup()
    kb.row(btn(tr("Yes"), f"ui:{action}!"), btn(tr("No"), "ui:status"))
    return kb


@bot.callback_query_handler(func=lambda c: is_auth_call(c, "ui:"))
def ui_callback(call):
    action = call.data[3:]
    chat, mid = call.message.chat.id, call.message.message_id

    def edit(text, kb=None):
        try:
            bot.edit_message_text(clip(text), chat, mid, reply_markup=kb)
        except Exception as e:
            if "not modified" not in str(e):
                log.warning("edit: %s", e)

    def send(text, kb=None):
        try:
            bot.send_message(chat, clip(text), reply_markup=kb)
        except Exception as e:
            log.warning("send: %s", e)

    if action == "status":
        edit(status_text(), main_kb())
    elif action == "queue":
        send(queue_text())
    elif action == "tail":
        send(tail_text(manager.current_out) if manager.current_out else tr("No job is running."))
    elif action == "sys":
        send(sys_text())
    elif action == "results":
        send(results_text(manager.run_dir or manager.work_dir))
    elif action in ("skip", "stop"):
        if not manager.is_running:
            edit(tr("The queue is not running."), main_kb())
        else:
            what = (tr("Abort the current job and continue with the next one?") if action == "skip"
                    else tr("Stop the whole queue?"))
            edit(what, confirm_kb(action))
    elif action == "skip!":
        edit(request_skip() if manager.is_running else tr("The queue is not running."), main_kb())
    elif action == "stop!":
        if manager.is_running:
            request_stop()
            edit("⏹ " + tr("Stopping the queue and ORCA processes…"), main_kb())
    elif action == "run":
        send(start_queue_in(manager.work_dir), main_kb())
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


# ============================================================
# TELEGRAM: HELP AND FILE UPLOADS
# ============================================================
HELP_TEXT = N_(
    "<b>ORCA Queue — command reference</b>\n\n"
    "<b>Files</b>\n"
    "/cd &lt;path&gt; · /ls [page] · /tree · /find &lt;name&gt;\n"
    "/mkdir · /mv · /cp &lt;source…&gt; &lt;target&gt; (wildcards: *.out)\n"
    "/rm &lt;name|wildcard&gt; — asks for confirmation\n"
    "/get &lt;file|wildcard&gt; — send files to the chat\n"
    "/zip [wildcards] [+gbw] — archive (default: .out .xyz .inp)\n"
    "Send a file to the chat to save it in the current folder.\n\n"
    "<b>Input generation</b>\n"
    "/gen [profile] [method] [charge] [multiplicity] [key=value…]\n"
    "   profiles: opt, freq, optfreq, sp, ts\n"
    "   keys: basis, solv, nprocs, maxcore, ri, aux, extra, files\n"
    "   example: /gen optfreq r2SCAN-3c 0 1 solv=toluene\n\n"
    "<b>Queue</b>\n"
    "/run — start or resume · /stop · /skip\n"
    "/status — status and optimisation progress\n"
    "/queue [add|rm|top|mv|clear] — view or edit the queue\n"
    "/tail [N] [file] — last lines of an .out file\n\n"
    "<b>Results</b>\n"
    "/results [e|csv] — energy table (e: sort by energy)\n\n"
    "<b>Automatic restarts</b> (/set autoretry, maxretry, imagcut)\n"
    "SCF not converged → SlowConv · optimisation cycles exhausted → MaxIter from the last geometry · "
    "imaginary frequencies → displacement along the mode, Opt Freq (one imaginary mode is expected for OptTS)\n\n"
    "<b>System</b>\n"
    "/sys — CPU, temperature, memory, disk, battery\n"
    "/set [key value] — settings (pause, quiet hours, cooling, language…)\n"
    "/rest &lt;min&gt; · /quiet 23-8|off · /cool &lt;°C&gt;|off · /version"
)

COMMANDS = [
    ("status", N_("queue status and progress")), ("queue", N_("show the queue")), ("run", N_("start the queue")),
    ("stop", N_("stop the queue")), ("skip", N_("skip the current job")), ("tail", N_("last lines of .out")),
    ("results", N_("energy table")), ("sys", N_("system resources")), ("gen", N_("create .inp from .xyz")),
    ("ls", N_("list files")), ("cd", N_("change folder")), ("get", N_("download a file")),
    ("zip", N_("archive results")), ("set", N_("settings")), ("help", N_("command reference")),
    ("version", N_("bot version")),
]


# Persistent buttons under the chat input: action → label
REPLY_BUTTONS = {
    "status": N_("Status"), "queue": N_("Queue"), "tail": N_("Output"),
    "results": N_("Results"), "sys": N_("System"), "help": N_("Help"),
}


def reply_button_action(text):
    """Action for a tapped persistent button (labels are compared in the current language)."""
    return next((a for a, label in REPLY_BUTTONS.items() if tr(label) == text), None)


def reply_keyboard():
    try:
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True,
                                       input_field_placeholder=tr("Command"))
    except TypeError:  # old pyTelegramBotAPI
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    names = [tr(label) for label in REPLY_BUTTONS.values()]
    kb.row(*names[:3])
    kb.row(*names[3:])
    return kb


WELCOME = N_("<b>ORCA Queue</b> on <b>{machine}</b>\n\n"
             "Runs ORCA jobs one after another and reports the results.\n\n"
             "• send an .inp file to save it in the current folder; /run starts the queue\n"
             "• /gen creates inputs from .xyz files\n"
             "• the buttons below show status, queue and results\n\n"
             "All commands: /help")


@bot.message_handler(commands=["start"], func=is_auth)
def send_welcome(message):
    caption = tr(WELCOME, machine=esc(MACHINE))
    avatar = os.path.join(SCRIPT_DIR, "orca-bot-avatar.png")
    try:
        if os.path.isfile(avatar):
            with open(avatar, "rb") as f:
                bot.send_photo(message.chat.id, f, caption=caption, reply_markup=reply_keyboard())
        else:
            bot.send_message(message.chat.id, caption, reply_markup=reply_keyboard())
    except Exception as e:
        log.warning("welcome: %s", e)
    reply(message, status_text(), main_kb())


@bot.message_handler(commands=["help"], func=is_auth)
def send_help(message):
    try:
        bot.send_message(message.chat.id, clip(tr(HELP_TEXT)), reply_markup=reply_keyboard())
    except Exception:
        reply(message, tr(HELP_TEXT))


@bot.message_handler(func=lambda m: is_auth(m) and reply_button_action(m.text or "") is not None,
                     content_types=["text"])
def reply_button(message):
    action = reply_button_action(message.text)
    if action == "status":
        reply(message, status_text(), main_kb())
    elif action == "queue":
        reply(message, queue_text(), main_kb())
    elif action == "tail":
        reply(message, tail_text(manager.current_out) if manager.current_out else tr("No job is running."))
    elif action == "results":
        reply(message, results_text(manager.run_dir or manager.work_dir))
    elif action == "sys":
        reply(message, sys_text())
    elif action == "help":
        send_help(message)


def set_bot_commands():
    try:
        bot.set_my_commands([types.BotCommand(c, tr(d)) for c, d in COMMANDS])
    except Exception as e:
        log.warning("Bot commands not set: %s", e)


def setup_bot_profile():
    """Bot name and description in Telegram (unless /set botprofile off)."""
    if not manager.settings.get("botprofile"):
        return
    want_name = f"ORCA Queue · {MACHINE}"[:64]
    try:
        cur = bot.get_my_name()
        if getattr(cur, "name", None) != want_name:   # Telegram strictly rate-limits name changes
            bot.set_my_name(want_name)
    except Exception as e:
        log.info("Bot name not changed: %s", e)
    try:
        bot.set_my_description(tr(
            "Job queue for the ORCA quantum chemistry package on {machine}.\n\n"
            "Runs jobs one after another, monitors convergence, reports energies and geometries, "
            "and restarts failed jobs automatically.", machine=MACHINE))
        bot.set_my_short_description(tr("ORCA job queue on {machine}", machine=MACHINE)[:120])
    except Exception as e:
        log.info("Bot description not changed: %s", e)


@bot.message_handler(content_types=["document"], func=is_auth)
def handle_docs(message):
    file_name = os.path.basename(message.document.file_name or "file")
    save_path = os.path.join(manager.work_dir, file_name)
    if os.path.exists(save_path):   # never overwrite silently: ask with a button
        if os.path.isdir(save_path):
            reply(message, "❌ " + tr("A folder with this name already exists: {path}", path=code(save_path)))
            return
        token = str(time.time_ns())
        manager.pending_up[token] = (message.document.file_id, save_path)
        kb = types.InlineKeyboardMarkup()
        kb.add(btn(tr("Overwrite"), f"up:{token}"), btn(tr("Cancel"), f"upno:{token}"))
        reply(message, tr("The file already exists:\n{path}\nOverwrite it?", path=code(save_path)), kb)
        return
    reply(message, save_upload(message.document.file_id, save_path))


def save_upload(file_id, save_path):
    """Downloads a file from Telegram to save_path; returns the reply text."""
    file_name = os.path.basename(save_path)
    run_dir = os.path.dirname(save_path)
    in_run_dir = manager.is_running and run_dir == manager.run_dir
    if in_run_dir and manager.current and manager.current["name"] == file_name:
        return "⚠️ " + tr("This .inp is being computed right now; not overwritten.")
    try:
        file_info = bot.get_file(file_id)
        downloaded = bot.download_file(file_info.file_path)
        existed = os.path.exists(save_path)
        with open(save_path, "wb") as f:
            f.write(downloaded)
        text = "✅ " + (tr("Saved (overwritten):") if existed else tr("Saved:")) + f"\n{code(save_path)}"
        if in_run_dir and file_name.endswith(".inp") and add_to_queue([file_name]):
            text += "\n" + tr("Added to the end of the queue.")
        return text
    except Exception as e:
        return "❌ " + tr("Error: {err}", err=esc(e)) + "\n" + tr("(Telegram lets bots download files up to 20 MB)")


@bot.callback_query_handler(func=lambda c: is_auth_call(c, "up:", "upno:"))
def upload_confirm(call):
    action, token = call.data.split(":", 1)
    pending = manager.pending_up.pop(token, None)
    if pending is None:
        text = tr("This request has expired.")
    elif action == "upno":
        text = tr("Cancelled; the file was not changed.")
    else:
        text = save_upload(*pending)
    try:
        bot.edit_message_text(clip(text), call.message.chat.id, call.message.message_id)
        bot.answer_callback_query(call.id)
    except Exception:
        pass


@bot.message_handler(commands=["version"], func=is_auth)
def version_cmd(message):
    reply(message, f"ORCA Queue {code(__version__)} · ORCA: {code(ORCA_PATH or tr('not found'))}")


# ============================================================
# TELEGRAM: FILE MANAGER
# ============================================================
@bot.message_handler(commands=["cd"], func=is_auth)
def change_dir(message):
    args = args_of(message)
    if not args:
        reply(message, tr("Current folder: {dir}", dir=code(manager.work_dir)))
        return
    new_dir = resolve(" ".join(args))
    if os.path.isdir(new_dir):
        manager.work_dir = new_dir
        save_state()
        reply(message, "✅ " + tr("Folder changed to:") + f"\n{code(new_dir)}")
    else:
        reply(message, "❌ " + tr("Folder not found: {dir}", dir=code(new_dir)))


@bot.message_handler(commands=["ls"], func=is_auth)
def list_files(message):
    wd = manager.work_dir
    try:
        items = sorted(os.listdir(wd), key=lambda n: (not os.path.isdir(os.path.join(wd, n)), n.lower()))
    except Exception as e:
        reply(message, "❌ " + tr("Access error: {err}", err=esc(e)))
        return
    if not items:
        reply(message, tr("The folder {dir} is empty.", dir=code(wd)))
        return
    args = args_of(message)
    page = int(args[0]) if args and args[0].isdigit() else 1
    per_page = 30
    total_pages = (len(items) + per_page - 1) // per_page
    page = min(max(page, 1), total_pages)
    start = (page - 1) * per_page
    lines = [f"{code(wd)}\n<b>" + tr("{n} items — page {p}/{total}", n=len(items), p=page, total=total_pages) + "</b>"]
    for n, name in enumerate(items[start:start + per_page], start + 1):
        path = os.path.join(wd, name)
        if os.path.isdir(path):
            lines.append(f"{n}. 📁 {code(name)}")
        else:
            try:
                size = fmt_size(os.path.getsize(path))
            except OSError:
                size = "?"
            lines.append(f"{n}. 📄 {code(name)} <i>{size}</i>")
    if page < total_pages:
        lines.append("\n" + tr("Next page: /ls {p}", p=page + 1))
    reply(message, "\n".join(lines))


@bot.message_handler(commands=["tree"], func=is_auth)
def tree_view(message):
    def generate(dir_path, prefix="", depth=2):
        if depth < 0:
            return []
        try:
            entries = sorted(os.listdir(dir_path))
        except OSError:
            return []
        out = []
        for i, entry in enumerate(entries):
            path = os.path.join(dir_path, entry)
            last = i == len(entries) - 1
            conn = "└── " if last else "├── "
            if os.path.isdir(path):
                out.append(f"{prefix}{conn}📁 {entry}/")
                out += generate(path, prefix + ("    " if last else "│   "), depth - 1)
            else:
                out.append(f"{prefix}{conn}{entry}")
        return out

    text = "\n".join([manager.work_dir] + generate(manager.work_dir))
    reply(message, f"<pre>{esc(clip(text, 3800))}</pre>")


@bot.message_handler(commands=["mkdir"], func=is_auth)
def make_dir(message):
    args = args_of(message)
    if not args:
        reply(message, tr("Usage: /mkdir &lt;folder&gt;"))
        return
    new_dir = resolve(" ".join(args))
    try:
        os.makedirs(new_dir, exist_ok=True)
        reply(message, "✅ " + tr("Folder created:") + f"\n{code(new_dir)}")
    except Exception as e:
        reply(message, "❌ " + tr("Error: {err}", err=esc(e)))


@bot.message_handler(commands=["rm"], func=is_auth)
def remove_item(message):
    args = args_of(message)
    if not args:
        reply(message, tr("Usage: /rm &lt;file, folder or wildcard&gt;"))
        return
    targets = sorted({t for a in args for t in glob.glob(resolve(a))})
    if not targets:
        reply(message, "❌ " + tr("Nothing found."))
        return
    home = os.path.expanduser("~")
    if any(t in ("/", home, manager.work_dir) for t in targets):
        reply(message, "⛔ " + tr("This cannot be deleted."))
        return
    token = str(time.time_ns())
    manager.pending_rm[token] = targets
    kb = types.InlineKeyboardMarkup()
    kb.add(btn(tr("Delete"), f"rm:{token}"), btn(tr("Cancel"), f"rmno:{token}"))
    listing = "\n".join(("📁 " if os.path.isdir(t) else "📄 ") + code(os.path.relpath(t, manager.work_dir))
                        for t in targets[:30])
    more = "\n" + tr("…and {n} more", n=len(targets) - 30) if len(targets) > 30 else ""
    reply(message, tr("Delete {n} items?", n=len(targets)) + f"\n{listing}{more}", kb)


@bot.callback_query_handler(func=lambda c: is_auth_call(c, "rm:", "rmno:"))
def remove_confirm(call):
    action, token = call.data.split(":", 1)
    targets = manager.pending_rm.pop(token, None)
    if targets is None:
        text = tr("This request has expired.")
    elif action == "rmno":
        text = tr("Cancelled.")
    else:
        done, errors = 0, []
        for t in targets:
            try:
                if os.path.isdir(t) and not os.path.islink(t):
                    shutil.rmtree(t)
                else:
                    os.remove(t)
                done += 1
            except Exception as e:
                errors.append(f"{os.path.basename(t)}: {e}")
        text = tr("Deleted: {n}", n=done)
        if errors:
            text += "\n❌ " + esc("\n".join(errors[:10]))
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id)
        bot.answer_callback_query(call.id)
    except Exception:
        pass


@bot.message_handler(commands=["cp", "mv"], func=is_auth)
def copy_or_move(message):
    is_mv = message.text.split()[0].split("@")[0] == "/mv"
    cmd = "/mv" if is_mv else "/cp"
    args = args_of(message)
    if len(args) < 2:
        reply(message, tr("Usage: {cmd} &lt;source&gt; [&lt;source&gt; …] &lt;target&gt;\n"
                          "Wildcards are allowed: {cmd} *.out archive/", cmd=cmd))
        return
    *patterns, dest = args
    abs_dest = resolve(dest)
    sources = sorted({s for p in patterns for s in glob.glob(resolve(p))})
    if not sources:
        reply(message, "❌ " + tr("Nothing matches {q}.", q=code(' '.join(patterns))))
        return
    try:
        if (len(sources) > 1 or dest.endswith("/")) and not os.path.isdir(abs_dest):
            os.makedirs(abs_dest, exist_ok=True)
        count, errors = 0, []
        for src in sources:
            try:
                if is_mv:
                    shutil.move(src, abs_dest)
                elif os.path.isdir(src):
                    target = os.path.join(abs_dest, os.path.basename(src)) if os.path.isdir(abs_dest) else abs_dest
                    shutil.copytree(src, target)
                else:
                    shutil.copy2(src, abs_dest)
                count += 1
            except Exception as e:
                errors.append(f"{os.path.basename(src)}: {e}")
        text = "✅ " + (tr("Moved: {n}", n=count) if is_mv else tr("Copied: {n}", n=count)) + f" → {code(abs_dest)}"
        if errors:
            text += "\n❌ " + tr("Errors:") + "\n" + esc("\n".join(errors[:10]))
        reply(message, text)
    except Exception as e:
        reply(message, "❌ " + tr("Error: {err}", err=esc(e)))


@bot.message_handler(commands=["find"], func=is_auth)
def find_file(message):
    args = args_of(message)
    if not args:
        reply(message, tr("Usage: /find &lt;part of a name&gt;"))
        return
    query = " ".join(args).lower()
    found = []
    for root, dirs, files in os.walk(manager.work_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in dirs + files:
            if query in name.lower():
                found.append(os.path.relpath(os.path.join(root, name), manager.work_dir))
        if len(found) > 500:
            break
    if not found:
        reply(message, "❌ " + tr("Nothing found."))
        return
    text = "<b>" + tr("Found: {n}", n=f"{len(found)}{'+' if len(found) > 500 else ''}") + "</b>\n"
    text += "\n".join(code(f) for f in found[:40])
    if len(found) > 40:
        text += "\n" + tr("…and {n} more", n=len(found) - 40)
    reply(message, text)


@bot.message_handler(commands=["get"], func=is_auth)
def get_file(message):
    args = args_of(message)
    if not args:
        reply(message, tr("Usage: /get &lt;file or wildcard&gt;"))
        return
    paths = sorted(p for a in args for p in glob.glob(resolve(a)) if os.path.isfile(p))
    if not paths:
        reply(message, "❌ " + tr("File not found."))
        return
    if len(paths) > 10:
        reply(message, "⚠️ " + tr("{n} files match; sending the first 10. Use /zip for all of them.", n=len(paths)))
    for p in paths[:10]:
        if os.path.getsize(p) > TG_UPLOAD_LIMIT:
            reply(message, "❌ " + tr("{name} is larger than 50 MB, the Telegram limit for bots.",
                                     name=code(os.path.basename(p))))
            continue
        try:
            with open(p, "rb") as f:
                bot.send_document(message.chat.id, f, visible_file_name=os.path.basename(p))
        except Exception as e:
            reply(message, f"❌ {code(os.path.basename(p))}: {esc(e)}")


@bot.message_handler(commands=["zip"], func=is_auth)
def zip_files(message):
    args = args_of(message)
    with_gbw = "+gbw" in args
    masks = [a for a in args if a != "+gbw"] or ["*.out", "*.xyz", "*.inp"]
    if with_gbw:
        masks.append("*.gbw")
    wd = manager.work_dir
    files = sorted({p for m in masks for p in glob.glob(resolve(m)) if os.path.isfile(p) and not p.endswith(".zip")})
    if not files:
        reply(message, "❌ " + tr("Nothing to archive."))
        return
    name = f"{os.path.basename(wd.rstrip('/')) or 'orca'}_{datetime.now():%Y%m%d_%H%M}.zip"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = os.path.join(tmp, name)
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for p in files:
                    z.write(p, os.path.relpath(p, wd))
            size = os.path.getsize(zpath)
            if size > TG_UPLOAD_LIMIT:
                reply(message, "❌ " + tr("The archive is {size}, above the 50 MB limit. Narrow the selection, "
                                         "e.g. /zip *.out", size=fmt_size(size)))
                return
            with open(zpath, "rb") as f:
                bot.send_document(message.chat.id, f, visible_file_name=name,
                                  caption=tr("{n} files, {size}", n=len(files), size=fmt_size(size)))
    except Exception as e:
        reply(message, "❌ " + tr("Archiving failed: {err}", err=esc(e)))


@bot.message_handler(commands=["tail"], func=is_auth)
def tail_cmd(message):
    args = args_of(message)
    n = 20
    if args and args[0].isdigit():
        n = min(int(args.pop(0)), 100)
    if args:
        path = resolve(" ".join(args))
    elif manager.current_out:
        path = manager.current_out
    else:
        reply(message, tr("No job is running. Usage: /tail [N] &lt;file&gt;"))
        return
    reply(message, tail_text(path, n))


# ============================================================
# TELEGRAM: INPUT GENERATION
# ============================================================
def norm_solvent(v):
    v = (v or "").strip()
    if v.lower() in ("", "none", "gas", "off", "vacuum"):
        return ""
    return v if "(" in v else f"CPCM({v})"


def build_keywords(job_kw, method, o):
    parts = ["!", job_kw, method]
    if "-3c" not in method.lower():  # composite methods carry their own basis
        ri = o["ri"] if o["ri"].lower() != "none" else ""
        parts += [ri, o["basis"], o["aux"] if ri else ""]
    parts += [norm_solvent(o["solv"]), o.get("extra", "")]
    return " ".join(p for p in parts if p)


def add_to_queue(names):
    """Adds .inp files to the queue (unless already waiting). Returns the number added."""
    added = 0
    with manager.lock:
        waiting = {e["name"] for e in manager.entries if e["status"] in ("pending", "running")}
        for n in names:
            if n not in waiting:
                manager.entries.append(new_entry(n))
                added += 1
    if added:
        save_state()
    return added


def gen_defaults():
    s = manager.settings
    return {"basis": s["basis"], "aux": s["aux"], "ri": s["ri"], "solv": s["solv"],
            "nprocs": s["nprocs"], "maxcore": s["maxcore"], "extra": "", "files": "*.xyz"}


def gen_core(wd, xyz_files, profile="opt", method=None, charge="0", mult="1", opts=None):
    """Creates .inp files from .xyz files in wd. Shared by /gen and the desktop window.
    Returns a dict: created (.inp names), moread (with MORead), errors, renamed, keywords."""
    o = gen_defaults()
    o.update(opts or {})
    method = method or manager.settings["method"]
    int(charge)
    if int(mult) < 1:
        raise ValueError(tr("multiplicity must be ≥ 1"))
    nprocs, maxcore = int(o["nprocs"]), int(o["maxcore"])

    # Name = part before the first "_" + method (+ profile). On name clashes the full file name is used.
    short = {f: os.path.splitext(f)[0].split("_")[0] for f in xyz_files}
    counts = {}
    for v in short.values():
        counts[v] = counts.get(v, 0) + 1
    job_kw, extra_block = PROFILES[profile]
    keywords = build_keywords(job_kw, method, o)
    safe_method = re.sub(r"[^\w.+-]", "_", method)
    running_name = manager.current["name"] if (manager.is_running and manager.current
                                               and manager.run_dir == wd) else None
    res = {"created": [], "moread": set(), "errors": [], "renamed": 0, "keywords": keywords}

    for xyz in xyz_files:
        full_base = os.path.splitext(xyz)[0]
        base = short[xyz] if counts[short[xyz]] == 1 else full_base
        res["renamed"] += base != short[xyz]
        job = f"{base}_{safe_method}" + ("" if profile == "opt" else f"_{profile}")
        if f"{job}.inp" == running_name:
            res["errors"].append(f"{xyz}: " + tr("{name} is being computed right now", name=f"{job}.inp"))
            continue
        try:
            coords = xyz_block(read_xyz_atoms(os.path.join(wd, xyz)))
            gbw = next((c for c in (f"{full_base}.gbw", f"{job}.gbw", f"{base}.gbw")
                        if os.path.exists(os.path.join(wd, c))), None)
            if gbw == f"{job}.gbw":
                guess = f"{job}_guess.gbw"  # ORCA overwrites its own .gbw, so read from a copy
                shutil.copy2(os.path.join(wd, gbw), os.path.join(wd, guess))
                gbw = guess
            parts = [keywords + (" MORead" if gbw else ""), "",
                     f"%pal\n   nprocs {nprocs}\nend", "", f"%maxcore {maxcore}", ""]
            if gbw:
                parts += [f'%moinp "{gbw}"', ""]
            if extra_block:
                parts += [extra_block, ""]
            parts += ["%output\n   print[p_mos] 1\nend", "",
                      f"* xyz {charge} {mult}", coords, "*", ""]
            with open(os.path.join(wd, f"{job}.inp"), "w", encoding="utf-8") as f:
                f.write("\n".join(parts))
            res["created"].append(f"{job}.inp")
            if gbw:
                res["moread"].add(f"{job}.inp")
        except Exception as e:
            res["errors"].append(f"{xyz}: {e}")
    if manager.is_running and manager.run_dir == wd:
        res["added"] = add_to_queue(res["created"])
    return res


@bot.message_handler(commands=["gen"], func=is_auth)
def generate_inputs(message):
    args = args_of(message)
    opts = gen_defaults()
    pos = []
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            k = k.lower()
            if k not in opts:
                reply(message, "❌ " + tr("Unknown key {key}. Allowed: {keys}", key=code(k), keys=', '.join(opts)))
                return
            opts[k] = v.replace(",", " ") if k == "extra" else v
        else:
            pos.append(a)
    profile = "opt"
    if pos and pos[0].lower() in PROFILES:
        profile = pos.pop(0).lower()
    method = pos[0] if len(pos) > 0 else manager.settings["method"]
    charge = pos[1] if len(pos) > 1 else "0"
    mult = pos[2] if len(pos) > 2 else "1"

    wd = manager.work_dir
    masks = opts["files"].split(",")
    xyz_files = sorted({os.path.basename(p) for m in masks for p in glob.glob(os.path.join(wd, m.strip()))
                        if p.endswith(".xyz") and not p.endswith("_trj.xyz") and os.path.isfile(p)})
    if not xyz_files:
        reply(message, "❌ " + tr("No matching .xyz files in {dir} ({mask}).", dir=code(wd), mask=esc(opts['files'])))
        return
    try:
        res = gen_core(wd, xyz_files, profile, method, charge, mult, opts)
    except ValueError:
        reply(message, "❌ " + tr("Charge must be an integer, multiplicity an integer ≥ 1, nprocs and maxcore "
                                 "numbers.\nExample: /gen opt wB97X-D3 0 1"))
        return

    created = res["created"]
    text = (tr("Profile: <b>{profile}</b> | charge: {charge} | multiplicity: {mult}",
               profile=profile, charge=charge, mult=mult) +
            f"\n{code(res['keywords'])}\n✅ " + tr("Inputs created: {n}", n=len(created)) + "\n")
    text += "\n".join(code(c + (" (MORead)" if c in res["moread"] else "")) for c in created[:30])
    if len(created) > 30:
        text += "\n" + tr("…and {n} more", n=len(created) - 30)
    if res["renamed"]:
        text += "\n" + tr("{n} files keep their full name to avoid name clashes.", n=res['renamed'])
    if res["errors"]:
        text += "\n\n❌ " + tr("Errors: {n}", n=len(res['errors'])) + "\n" + esc("\n".join(res["errors"][:15]))
    kb = None
    if res.get("added"):
        text += "\n" + tr("Added to the running queue: {n}", n=res['added'])
    elif created and not manager.is_running:
        kb = types.InlineKeyboardMarkup()
        kb.add(btn("▶ " + tr("Start the queue"), "ui:run"))
    reply(message, text, kb)


# ============================================================
# TELEGRAM: QUEUE
# ============================================================
def prepare_queue(run_dir, reset=True):
    """Builds the queue from the .inp files in a folder: the previous order is kept, new files go last.
    reset=True (start): everything except excluded entries is pending again; False (window view): statuses kept."""
    try:
        names = sorted(f for f in os.listdir(run_dir) if f.endswith(".inp"))
    except OSError:
        names = []
    with manager.lock:
        same = manager.run_dir == run_dir
        old = {e["name"]: e for e in manager.entries} if same else {}
        order = list(dict.fromkeys(e["name"] for e in manager.entries if e["name"] in names)) if same else []
        order += [n for n in names if n not in order]
        entries = []
        for n in order:
            e = old.get(n)
            if e is None:
                e = new_entry(n)
            elif reset and e["status"] != "excluded":
                e = new_entry(n)
            entries.append(e)
        if not reset and manager.is_running:      # nothing is dropped while a job runs
            entries += [e for e in manager.entries if e["name"] not in names]
        changed = not same or [e["name"] for e in entries] != [e["name"] for e in manager.entries]
        manager.run_dir = run_dir
        manager.entries = entries
    if changed or reset:
        save_state()
    return entries


def start_queue_in(run_dir):
    with manager.lock:
        if manager.is_running:
            return "⚠️ " + tr("The queue is already running. /status")
    if not os.path.isfile(ORCA_PATH) or not os.access(ORCA_PATH, os.X_OK):
        return "❌ " + tr("ORCA not found at:") + f"\n{code(ORCA_PATH)}"
    entries = prepare_queue(run_dir, reset=True)
    if not entries:
        return "❌ " + tr("No .inp files in the current folder. Create them with /gen")
    todo = len(pending_needs_calc())
    start_worker()
    return ("▶ " + tr("<b>Queue started</b>") + "\n" +
            tr("Inputs: {n} (to compute: {todo})", n=len(entries), todo=todo) + "\n" +
            tr("Folder: {dir}", dir=code(run_dir)))


@bot.message_handler(commands=["run"], func=is_auth)
def start_queue(message):
    reply(message, start_queue_in(manager.work_dir), main_kb())


@bot.message_handler(commands=["status"], func=is_auth)
def check_status(message):
    reply(message, status_text(), main_kb())


@bot.message_handler(commands=["stop"], func=is_auth)
def stop_queue(message):
    if not manager.is_running:
        reply(message, tr("The queue is not running."))
        return
    reply(message, "⏹ " + tr("Stopping the queue and ORCA processes…"))
    request_stop()


@bot.message_handler(commands=["skip"], func=is_auth)
def skip_cmd(message):
    if not manager.is_running:
        reply(message, tr("The queue is not running."))
        return
    reply(message, request_skip())


@bot.message_handler(commands=["queue"], func=is_auth)
def queue_cmd(message):
    args = args_of(message)
    if not args:
        reply(message, queue_text(), main_kb())
        return
    sub, rest = args[0].lower(), args[1:]
    with manager.lock:
        es = manager.entries

        def idx(s):
            i = int(s) - 1
            if not 0 <= i < len(es):
                raise IndexError
            return i

        try:
            if sub == "add":
                run_dir = manager.run_dir or manager.work_dir
                if not manager.entries:
                    manager.run_dir = run_dir
                names = sorted({os.path.basename(p) for m in (rest or ["*.inp"])
                                for p in glob.glob(resolve(m, run_dir)) if p.endswith(".inp")})
                n = add_to_queue(names)
                text = tr("Added: {n}", n=n) + ("" if manager.is_running else "\n" + tr("/run starts the queue"))
            elif sub == "rm":
                ids = sorted({idx(x) for x in rest}, reverse=True)
                removed = []
                for i in ids:
                    if es[i]["status"] == "running":
                        continue
                    removed.append(es.pop(i)["name"])
                text = tr("Removed from the queue: {n}", n=len(removed))
            elif sub == "top":
                i = idx(rest[0])
                e = es.pop(i)
                first = next((k for k, x in enumerate(es) if x["status"] == "pending"), len(es))
                es.insert(first, e)
                text = tr("{name} will run next.", name=code(e['name']))
            elif sub == "mv":
                i, j = idx(rest[0]), int(rest[1]) - 1
                e = es.pop(i)
                es.insert(max(0, min(j, len(es))), e)
                text = tr("{name} → position {pos}", name=code(e['name']), pos=max(1, min(j + 1, len(es))))
            elif sub == "clear":
                manager.entries = [e for e in es if e["status"] == "running"]
                text = tr("Queue cleared (except the running job)") if manager.entries else tr("Queue cleared")
            else:
                text = tr("Usage:\n/queue — show\n/queue add [wildcard] — add .inp files\n"
                          "/queue rm &lt;no.…&gt; — remove\n/queue top &lt;no.&gt; — run next\n"
                          "/queue mv &lt;no.&gt; &lt;position&gt;\n/queue clear — clear")
        except (IndexError, ValueError):
            text = "❌ " + tr("Invalid number. See /queue")
    save_state()
    reply(message, text)


@bot.message_handler(commands=["results"], func=is_auth)
def results_cmd(message):
    args = [a.lower() for a in args_of(message)]
    d = manager.work_dir
    if "csv" in args:
        data = results_csv(d)
        try:
            bot.send_document(message.chat.id, io.BytesIO(data),
                              visible_file_name=f"results_{os.path.basename(d.rstrip('/')) or 'orca'}.csv")
        except Exception as e:
            reply(message, f"❌ {esc(e)}")
        return
    reply(message, results_text(d, sort_energy="e" in args))


@bot.message_handler(commands=["sys"], func=is_auth)
def sys_cmd(message):
    reply(message, sys_text())


# ============================================================
# TELEGRAM: SETTINGS
# ============================================================
def set_setting(key, value):
    """Validates and stores a setting. Returns the reply text."""
    if key not in DEFAULT_SETTINGS:
        raise ValueError(tr("unknown setting {key}", key=key))
    kind = type(DEFAULT_SETTINGS[key])
    if kind is bool:
        v = parse_bool(value)
    elif kind is int:
        v = 0 if str(value).lower() in ("off", "выкл", "вимк") else int(value)
        if v < 0:
            raise ValueError(tr("a number ≥ 0 is required"))
    elif kind is float:
        v = float(str(value).replace(",", "."))
        if v < 0:
            raise ValueError(tr("a number ≥ 0 is required"))
    else:
        v = str(value).strip()
        if key == "quiet":
            if v.lower() in ("off", "выкл", "вимк", "none", ""):
                v = ""
            elif not re.fullmatch(r"\d{1,2}-\d{1,2}", v) or max(map(int, v.split("-"))) > 23:
                raise ValueError(tr("format: 23-8 (hours) or off"))
    manager.settings[key] = v
    save_state()
    return show_value(key)


def set_language(value):
    """/set lang: stored in the launch config, applied immediately."""
    v = str(value).strip().lower()[:2]
    if v not in LANGS:
        raise ValueError(tr("allowed: {values}", values=", ".join(LANGS)))
    write_config({"ORCA_BOT_LANG": v})
    threading.Thread(target=set_bot_commands, daemon=True).start()
    threading.Thread(target=setup_bot_profile, daemon=True).start()
    return f"lang = {code(v)} ({LANGS[v]})"


def show_value(key):
    if key == "lang":
        return f"lang = {code(LANG)}"
    v = manager.settings[key]
    if isinstance(v, bool):
        v = "on" if v else "off"
    elif key == "quiet" and not v:
        v = "off"
    elif key == "cool" and not v:
        v = "off"
    return f"{key} = {code(v)}"


@bot.message_handler(commands=["set"], func=is_auth)
def set_cmd(message):
    args = args_of(message)
    if len(args) < 2:
        lines = [tr("<b>Settings</b> (/set key value)")]
        for k in list(DEFAULT_SETTINGS) + ["lang"]:
            lines.append(f"{show_value(k)} — <i>{esc(tr(SETTINGS_HELP[k]))}</i>")
        reply(message, "\n".join(lines))
        return
    try:
        key = args[0].lower()
        value = " ".join(args[1:])
        reply(message, "✅ " + (set_language(value) if key == "lang" else set_setting(key, value)))
    except ValueError as e:
        reply(message, f"❌ {esc(e)}")


def alias(key, unit=""):
    def handler(message):
        args = args_of(message)
        if not args:
            reply(message, show_value(key) + unit)
            return
        try:
            reply(message, "✅ " + set_setting(key, args[0]) + unit)
        except ValueError as e:
            reply(message, f"❌ {esc(e)}")
    return handler


bot.message_handler(commands=["rest"], func=is_auth)(alias("rest", " min"))
bot.message_handler(commands=["quiet"], func=is_auth)(alias("quiet"))
bot.message_handler(commands=["cool"], func=is_auth)(alias("cool", " °C"))


@bot.message_handler(func=lambda m: not is_auth(m), content_types=["text", "document"])
def unauthorized(message):
    log.warning("Unauthorised user: chat_id=%s @%s", message.chat.id,
                getattr(message.from_user, "username", None))


# ============================================================
# BACKGROUND CHECKS: quiet-hours summary, laptop power
# ============================================================
def ticker():
    last_ac, low_warned = None, False
    while True:
        time.sleep(60)
        try:
            flush_digest()
            ac, cap, _ = power_info()
            if manager.is_running and ac is not None:
                if last_ac is True and ac is False:
                    notify("⚠️ " + tr("The laptop is on battery power while a job is running."), "alert")
                elif last_ac is False and ac is True:
                    notify(tr("Mains power restored."))
                if ac is False and cap is not None and cap <= 20 and not low_warned:
                    notify("⚠️ " + tr("Battery at {cap}%: the job may be interrupted.", cap=cap), "alert")
                    low_warned = True
            if ac:
                low_warned = False
            last_ac = ac
        except Exception as e:
            log.warning("ticker: %s", e)


# ============================================================
# RESUME AFTER RESTART AND SHUTDOWN
# ============================================================
def resume_after_restart(running):
    """Resumes the queue from saved state (and re-attaches to a live ORCA process)."""
    if not manager.active or not manager.run_dir or not os.path.isdir(manager.run_dir):
        return
    adopt = None
    with manager.lock:
        for e in manager.entries:
            if e["status"] == "running":
                e["status"] = "pending"
        if running:
            e = next((x for x in manager.entries if x["name"] == running["name"]), None)
            if e and pid_is_our_orca(running["pid"], running["name"]):
                adopt = (e, running["pid"])
    if not manager.settings.get("autoresume"):
        if adopt:
            notify(tr("ORCA is still computing {name}, but autoresume is off.\n/run resumes the queue.",
                      name=code(adopt[0]['name'])), "alert")
        manager.active = False
        save_state()
        return
    if not adopt and not next_pending():
        manager.active = False
        save_state()
        return
    notify("▶ " + tr("Resuming the queue after a restart: {dir}", dir=code(manager.run_dir)), "alert")
    start_worker(adopt)


def shutdown(reason=""):
    """Clean shutdown: ORCA is stopped, the queue resumes on the next start."""
    if manager.is_running:
        manager.shutting_down = True
        request_stop(user=False)
        deadline = time.time() + 20
        while manager.is_running and time.time() < deadline:
            time.sleep(0.2)
        text = (tr("The bot was shut down; the queue resumes on the next start.")
                if manager.settings.get("autoresume") else tr("The bot was shut down; the queue is stopped."))
        notify("⏹ " + text + (f" ({reason})" if reason else ""), "alert")
    save_state()


# ============================================================
# DESKTOP WINDOWS (tkinter)
# ============================================================
try:
    from telebot.apihelper import ApiTelegramException
except Exception:  # very old pyTelegramBotAPI
    ApiTelegramException = Exception

WM_CLASS = "orca-bot"   # matches StartupWMClass in the .desktop file (taskbar icon)


THEME = {
    "bg": "#f3f5f8",          # window
    "surface": "#ffffff",     # cards, table
    "border": "#d5dbe3",
    "text": "#16202c",
    "muted": "#5f6b7a",
    "accent": "#1f5fbf",
    "accent_dark": "#174a96",
    "danger": "#c4362f",
    "danger_dark": "#9e2a24",
    "side": "#17212e",        # sidebar
    "side_card": "#212d3c",
    "side_text": "#e6ebf2",
    "side_muted": "#93a1b3",
    "row_done": "#edf7f0",
    "row_failed": "#fbeceb",
    "row_running": "#eaf1fb",
    "row_excluded": "#a0a9b5",
}
FONT = ("DejaVu Sans", 10)
FONT_BOLD = ("DejaVu Sans", 10, "bold")
FONT_TITLE = ("DejaVu Sans", 15, "bold")
FONT_SMALL = ("DejaVu Sans", 9)
FONT_MONO = ("DejaVu Sans Mono", 9)


def apply_theme(win):
    """Restrained light ttk theme with a blue accent."""
    from tkinter import ttk
    t = THEME
    try:
        win.configure(bg=t["bg"])
        st = ttk.Style(win)
        if "clam" in st.theme_names():
            st.theme_use("clam")
        st.configure(".", background=t["bg"], foreground=t["text"], font=FONT, bordercolor=t["border"])
        st.configure("TFrame", background=t["bg"])
        st.configure("Card.TFrame", background=t["surface"], relief="solid", borderwidth=1)
        st.configure("TLabel", background=t["bg"], foreground=t["text"])
        st.configure("Card.TLabel", background=t["surface"])
        st.configure("Muted.TLabel", foreground=t["muted"])
        st.configure("CardMuted.TLabel", background=t["surface"], foreground=t["muted"])
        st.configure("Title.TLabel", font=FONT_TITLE)
        st.configure("Section.TLabel", foreground=t["muted"], font=("DejaVu Sans", 9, "bold"))
        st.configure("CardSection.TLabel", background=t["surface"], foreground=t["muted"],
                     font=("DejaVu Sans", 9, "bold"))
        st.configure("Warn.TLabel", foreground=t["danger"])
        st.configure("Info.TLabel", foreground=t["accent_dark"])
        st.configure("TButton", background=t["surface"], foreground=t["text"], bordercolor=t["border"],
                     lightcolor=t["surface"], darkcolor=t["surface"], focuscolor=t["accent"], padding=(10, 5))
        st.map("TButton", background=[("disabled", t["bg"]), ("active", "#e8edf4")],
               foreground=[("disabled", "#a7b0bc")])
        st.configure("Accent.TButton", background=t["accent"], foreground="white", bordercolor=t["accent_dark"],
                     lightcolor=t["accent"], darkcolor=t["accent"], font=FONT_BOLD)
        st.map("Accent.TButton", background=[("disabled", "#9db5dc"), ("active", t["accent_dark"])],
               foreground=[("disabled", "white")])
        st.configure("Danger.TButton", background=t["surface"], foreground=t["danger"], bordercolor=t["danger"],
                     lightcolor=t["surface"], darkcolor=t["surface"], font=FONT_BOLD)
        st.map("Danger.TButton", background=[("active", "#fbeceb")],
               foreground=[("disabled", "#d9a5a2")], bordercolor=[("disabled", t["border"])])
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            st.configure(w, fieldbackground=t["surface"], bordercolor=t["border"], lightcolor=t["border"],
                         arrowcolor=t["muted"], padding=3)
        st.configure("Treeview", background=t["surface"], fieldbackground=t["surface"], foreground=t["text"],
                     rowheight=26, bordercolor=t["border"])
        st.map("Treeview", background=[("selected", t["accent"])], foreground=[("selected", "white")])
        st.configure("Treeview.Heading", background=t["bg"], foreground=t["muted"], font=FONT_BOLD,
                     bordercolor=t["border"], relief="flat", padding=(6, 4))
        st.map("Treeview.Heading", background=[("active", "#e8edf4")])
        st.configure("Vertical.TScrollbar", background=t["bg"], troughcolor=t["surface"], bordercolor=t["border"],
                     arrowcolor=t["muted"])
    except Exception as e:
        log.debug("theme: %s", e)


def set_window_icon(win):
    import tkinter as tk
    apply_theme(win)
    p = os.path.join(SCRIPT_DIR, "orca-bot.png")
    if os.path.isfile(p):
        try:
            img = tk.PhotoImage(file=p)
            win.iconphoto(True, img)
            win._icon_ref = img
        except Exception:
            pass


def gui_message(kind, title, text):
    """A message box without a main window. kind: info | warning | error | yesno."""
    import tkinter as tk
    from tkinter import messagebox
    r = tk.Tk(className=WM_CLASS)
    r.withdraw()
    set_window_icon(r)
    try:
        if kind == "yesno":
            return messagebox.askyesno(title, text, parent=r)
        getattr(messagebox, f"show{kind}")(title, text, parent=r)
    finally:
        r.destroy()


def open_path(path):
    try:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as e:
        log.warning("xdg-open: %s", e)


def setup_dialog(parent=None):
    """Setup window: language, token, chat id, ORCA path, computer name. True if saved."""
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    win = tk.Toplevel(parent) if parent else tk.Tk(className=WM_CLASS)
    win.title(tr("ORCA Queue — setup"))
    win.resizable(False, False)
    set_window_icon(win)
    result = {"ok": False}

    frm = ttk.Frame(win, padding=20)
    frm.grid(sticky="nsew")
    ttk.Label(frm, text=tr("Setup"), style="Title.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
    intro = tr("Each computer needs its own Telegram bot: one bot cannot serve two machines.\n\n"
               "1. In Telegram, open @BotFather → /newbot and copy the token.\n"
               "2. Paste the token below and press “Check”.\n"
               "3. Send /start to your bot in Telegram and press “Detect”.")
    ttk.Label(frm, text=intro, style="Muted.TLabel", justify="left", wraplength=580).grid(
        row=1, column=0, columnspan=3, sticky="w", pady=(4, 14))
    lang_names = list(LANGS.values())
    lang_var = tk.StringVar(value=LANGS[LANG])
    token_var = tk.StringVar(value=TELEGRAM_TOKEN)
    chat_var = tk.StringVar(value=str(CHAT_ID or ""))
    detected_user = {}   # who wrote to the bot in a group (becomes ORCA_BOT_USERS)
    orca_var = tk.StringVar(value=ORCA_PATH)
    name_var = tk.StringVar(value=MACHINE)
    info_var = tk.StringVar(value="")

    def row(r, label, widget, button=None):
        ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=4)
        widget.grid(row=r, column=1, sticky="ew", pady=4)
        if button:
            button.grid(row=r, column=2, sticky="ew", padx=(8, 0), pady=4)

    def tb():
        return telebot.TeleBot(token_var.get().strip())

    def check_token():
        try:
            me = tb().get_me()
            info_var.set("✓ " + tr("Token accepted: bot @{name}", name=me.username))
            return True
        except Exception as e:
            info_var.set("✗ " + tr("Token rejected: {err}", err=e))
            return False

    def detect_chat():
        if not check_token():
            return
        try:
            ups = tb().get_updates(timeout=1, limit=100)
        except ApiTelegramException as e:
            if getattr(e, "error_code", None) == 409:
                info_var.set("✗ " + tr("This bot is already running elsewhere. Stop it there or create a new bot."))
            else:
                info_var.set(f"✗ {e}")
            return
        except Exception as e:
            info_var.set(f"✗ {e}")
            return
        msgs = [u.message for u in ups if getattr(u, "message", None)]
        if not msgs:
            info_var.set(tr("No messages yet. Send /start to the bot in Telegram and press “Detect” again."))
            return
        m = msgs[-1]
        chat_var.set(str(m.chat.id))
        who = getattr(m.from_user, "username", None) or getattr(m.from_user, "first_name", "")
        if m.chat.id < 0 and getattr(m.from_user, "id", None):   # a group: remember who wrote
            detected_user["id"] = m.from_user.id
            info_var.set("✓ " + tr("Group found (id {chat}). Only {who} (id {uid}) will be able to control the bot; "
                                   "add other people to ORCA_BOT_USERS.", chat=m.chat.id, who=who,
                                   uid=m.from_user.id))
        else:
            info_var.set("✓ " + tr("Chat found: {who} (id {chat})", who=who, chat=m.chat.id))

    def browse():
        p = filedialog.askopenfilename(parent=win, title=tr("Locate the orca executable"),
                                       initialdir=os.path.dirname(orca_var.get()) or os.path.expanduser("~"))
        if p:
            orca_var.set(p)

    row(2, tr("Language:"), ttk.Combobox(frm, textvariable=lang_var, values=lang_names, state="readonly"))
    row(3, tr("Bot token:"), ttk.Entry(frm, textvariable=token_var, width=52),
        ttk.Button(frm, text=tr("Check"), command=check_token))
    row(4, tr("Chat ID:"), ttk.Entry(frm, textvariable=chat_var),
        ttk.Button(frm, text=tr("Detect"), command=detect_chat))
    orca_box = ttk.Combobox(frm, textvariable=orca_var, values=find_orca())
    row(5, tr("ORCA path:"), orca_box, ttk.Button(frm, text=tr("Browse…"), command=browse))
    row(6, tr("Computer name:"), ttk.Entry(frm, textvariable=name_var))
    ttk.Label(frm, textvariable=info_var, style="Info.TLabel", wraplength=580,
              justify="left").grid(row=7, column=0, columnspan=3, sticky="w", pady=(10, 4))

    def save():
        token = token_var.get().strip()
        if not re.fullmatch(r"\d+:[\w-]{20,}", token):
            messagebox.showerror(tr("Setup"), tr("This does not look like a bot token (format: 123456:ABC…)."),
                                 parent=win)
            return
        try:
            chat = int(chat_var.get().strip())
        except ValueError:
            messagebox.showerror(tr("Setup"), tr("Chat ID must be a number. Press “Detect”."), parent=win)
            return
        orca = os.path.expanduser(orca_var.get().strip())
        if not looks_like_orca(orca) and not messagebox.askyesno(
                tr("Setup"), tr("This path does not look like ORCA (no orca_* modules next to it).\n"
                                "Save anyway? Jobs will not start until the path is correct."), parent=win):
            return
        lang = next((k for k, v in LANGS.items() if v == lang_var.get()), "en")
        values = {"ORCA_BOT_TOKEN": token, "ORCA_BOT_CHAT_ID": chat, "ORCA_PATH": orca, "ORCA_BOT_LANG": lang,
                  "MACHINE_NAME": name_var.get().strip() or socket.gethostname().split(".")[0]}
        if chat < 0 and detected_user.get("id") and not ALLOWED_USERS:
            values["ORCA_BOT_USERS"] = detected_user["id"]
        write_config(values)
        result["ok"] = True
        win.destroy()

    btns = ttk.Frame(frm)
    btns.grid(row=8, column=0, columnspan=3, sticky="e", pady=(12, 0))
    ttk.Button(btns, text=tr("Cancel"), command=win.destroy).pack(side="right", padx=(8, 0))
    ttk.Button(btns, text=tr("Save"), style="Accent.TButton", command=save).pack(side="right")
    frm.columnconfigure(1, weight=1)

    if parent:
        win.transient(parent)
        win.grab_set()
        parent.wait_window(win)
    else:
        win.mainloop()
    return result["ok"]


def restart_self():
    shutdown(tr("restart"))
    log.info("Restarting…")
    os.execv(sys.executable, [sys.executable] + sys.argv)


def short_path(p, n=64):
    p = str(p or "")
    home = os.path.expanduser("~")
    if p.startswith(home):
        p = "~" + p[len(home):]
    return p if len(p) <= n else p[:18] + "…" + p[-(n - 19):]


def _noemoji_vs(s):
    return str(s).replace("️", "")   # Tk draws the emoji variation selector as an empty box


def gen_dialog(parent, wd, xyz_files, on_done=None):
    """Window: .xyz → .inp (profile, method, charge, multiplicity…)."""
    import tkinter as tk
    from tkinter import ttk, messagebox
    s = manager.settings
    win = tk.Toplevel(parent)
    win.title(tr("ORCA Queue — new inputs"))
    win.resizable(False, False)
    set_window_icon(win)
    frm = ttk.Frame(win, padding=20)
    frm.pack(fill="both")
    more = " " + tr("and {n} more", n=len(xyz_files) - 6) if len(xyz_files) > 6 else ""
    names = ", ".join(xyz_files[:6]) + more
    ttk.Label(frm, text=tr("Create inputs from {n} .xyz files", n=len(xyz_files)), style="Title.TLabel").grid(
        row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(frm, text=names, style="Muted.TLabel", wraplength=440).grid(row=1, column=0, columnspan=2,
                                                                           sticky="w", pady=(2, 12))
    v = {k: tk.StringVar(value=str(val)) for k, val in (
        ("profile", "opt"), ("method", s["method"]), ("charge", "0"), ("mult", "1"),
        ("basis", s["basis"]), ("solv", s["solv"]), ("nprocs", s["nprocs"]), ("maxcore", s["maxcore"]))}
    rows = [(tr("Job type"), ttk.Combobox(frm, textvariable=v["profile"], values=list(PROFILES), state="readonly",
                                          width=28)),
            (tr("Method"), ttk.Entry(frm, textvariable=v["method"], width=30)),
            (tr("Charge"), ttk.Spinbox(frm, textvariable=v["charge"], from_=-10, to=10, width=28)),
            (tr("Multiplicity"), ttk.Spinbox(frm, textvariable=v["mult"], from_=1, to=10, width=28)),
            (tr("Basis set"), ttk.Entry(frm, textvariable=v["basis"], width=30)),
            (tr("Solvent"), ttk.Entry(frm, textvariable=v["solv"], width=30)),
            (tr("Cores (nprocs)"), ttk.Spinbox(frm, textvariable=v["nprocs"], from_=1, to=256, width=28)),
            (tr("Memory per core, MB"), ttk.Spinbox(frm, textvariable=v["maxcore"], from_=100, to=100000,
                                                    increment=100, width=28))]
    for i, (label, w) in enumerate(rows, start=2):
        ttk.Label(frm, text=label).grid(row=i, column=0, sticky="w", padx=(0, 12), pady=3)
        w.grid(row=i, column=1, sticky="ew", pady=3)
    hint = ttk.Label(frm, text=tr("opt — geometry optimisation · freq — frequencies · optfreq — both · "
                                  "sp — single point · ts — transition state. Composite “-3c” methods "
                                  "carry their own basis set."),
                     style="Muted.TLabel", wraplength=440, justify="left")
    hint.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="w", pady=(10, 0))

    def create():
        try:
            res = gen_core(wd, xyz_files, v["profile"].get(), v["method"].get().strip(), v["charge"].get().strip(),
                           v["mult"].get().strip(), {"basis": v["basis"].get().strip(), "solv": v["solv"].get().strip(),
                                                     "nprocs": v["nprocs"].get(), "maxcore": v["maxcore"].get()})
        except ValueError as e:
            messagebox.showerror("ORCA Queue", tr("Check the numbers (charge, multiplicity, cores, memory).") +
                                 f"\n{e}", parent=win)
            return
        text = tr("Inputs created: {n}", n=len(res['created'])) + "\n\n" + "\n".join(res["created"][:12])
        if res["errors"]:
            text += "\n\n" + tr("Errors:") + "\n" + "\n".join(res["errors"][:8])
        messagebox.showinfo("ORCA Queue", text, parent=win)
        if res["created"]:
            notify(tr("Inputs added on the computer ({n}): ", n=len(res['created']))
                   + ", ".join(code(c) for c in res["created"][:10]))
        win.destroy()
        if on_done:
            on_done(res)

    btns = ttk.Frame(frm)
    btns.grid(row=len(rows) + 3, column=0, columnspan=2, sticky="e", pady=(14, 0))
    ttk.Button(btns, text=tr("Cancel"), command=win.destroy).pack(side="right", padx=(8, 0))
    ttk.Button(btns, text=tr("Create inputs"), style="Accent.TButton", command=create).pack(side="right")
    win.transient(parent)
    win.grab_set()


def local_gui(bot_name):
    import base64
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    try:   # drag and drop needs tkinterdnd2 (installed by install.sh)
        from tkinterdnd2 import TkinterDnD, DND_FILES
        root = TkinterDnD.Tk(className=WM_CLASS)
        dnd = True
    except Exception as e:
        log.info("Drag and drop unavailable (%s)", e)
        root = tk.Tk(className=WM_CLASS)
        dnd = False
    t = THEME
    root.title(f"ORCA Queue — {MACHINE}")
    root.geometry("1180x720")
    root.minsize(1000, 640)
    set_window_icon(root)

    def gui_dir():
        return manager.run_dir if manager.is_running else manager.work_dir

    # ================= sidebar: structure and system =================
    SIDE_W = 280
    side = tk.Frame(root, bg=t["side"], width=SIDE_W, padx=16, pady=16)
    side.pack(side="left", fill="y")
    side.pack_propagate(False)

    def side_label(parent, text="", var=None, fg=None, font=FONT, **kw):
        return tk.Label(parent, text=text, textvariable=var, bg=parent["bg"], fg=fg or t["side_text"], font=font,
                        anchor="w", justify="left", **kw)

    side_label(side, "ORCA Queue", font=("DejaVu Sans", 16, "bold")).pack(fill="x")
    side_label(side, MACHINE, fg=t["side_muted"], font=FONT_SMALL).pack(fill="x", pady=(0, 14))

    side_label(side, tr("STRUCTURE"), fg=t["side_muted"], font=("DejaVu Sans", 8, "bold")).pack(fill="x")
    PREVIEW = SIDE_W - 32
    mol_box = tk.Frame(side, bg=t["surface"], width=PREVIEW, height=PREVIEW)
    mol_box.pack(pady=(4, 2))
    mol_box.pack_propagate(False)
    mol = tk.Label(mol_box, bg=t["surface"], fg=t["muted"], font=FONT_SMALL, wraplength=PREVIEW - 20,
                   text=tr("No structure"))
    mol.pack(fill="both", expand=True)
    mol_caption = tk.StringVar()
    side_label(side, var=mol_caption, fg=t["side_muted"], font=FONT_SMALL, wraplength=PREVIEW).pack(fill="x")

    side_label(side, tr("SYSTEM"), fg=t["side_muted"], font=("DejaVu Sans", 8, "bold")).pack(fill="x", pady=(16, 2))
    sys_var = tk.StringVar(value="…")
    side_label(side, var=sys_var, font=FONT_MONO).pack(fill="x")

    mol_state = {"key": None, "busy": False}

    def preview_target():
        """.xyz for the preview: the running job, otherwise the selected row."""
        d = gui_dir()
        names = []
        if manager.is_running and manager.current:
            names.append(manager.current["name"])
        names += [tree.set(i, "file") for i in tree.selection()]
        for n in names:
            xyz = os.path.join(d, n[:-4] + ".xyz")
            if os.path.isfile(xyz):
                return xyz
        return None

    def update_preview():
        xyz = preview_target()
        try:
            key = (xyz, os.path.getmtime(xyz)) if xyz else None
        except OSError:
            key = None
        if key == mol_state["key"] or mol_state["busy"]:
            return
        mol_state["key"] = key
        if not xyz:
            mol.configure(image="", text=tr("No structure"))
            mol.image = None
            mol_caption.set("")
            return
        mol_state["busy"] = True

        def work():
            png = render_molecule(xyz, figsize=PREVIEW / 100, dpi=100)
            try:
                natoms = len(read_xyz_atoms(xyz))
            except Exception:
                natoms = None

            def show():
                mol_state["busy"] = False
                if png:
                    img = tk.PhotoImage(data=base64.b64encode(png).decode())
                    mol.configure(image=img, text="")
                    mol.image = img
                else:
                    mol.configure(image="", text=tr("Preview unavailable (matplotlib is required)"))
                    mol.image = None
                cap = os.path.basename(xyz)
                if natoms:
                    cap += " · " + tr("{n} atoms", n=natoms)
                mol_caption.set(cap)
            root.after(0, show)
        threading.Thread(target=work, daemon=True).start()

    def update_system():
        def work():
            try:
                cpu = cpu_usage(0.5)
                temp = cpu_temp()
                m = mem_info()
                lines = [f"{tr('CPU'):<8}{cpu:5.0f} %" if cpu is not None else f"{tr('CPU'):<8}    —"]
                if temp is not None:
                    lines.append(f"{tr('Temp'):<8}{temp:5.0f} °C")
                if "MemTotal" in m:
                    used = m["MemTotal"] - m.get("MemAvailable", 0)
                    lines.append(f"{tr('Memory'):<8}{100 * used / m['MemTotal']:5.0f} %  "
                                 f"{used / 1024**3:.1f}/{m['MemTotal'] / 1024**3:.0f} {tr('GB')}")
                try:
                    du = shutil.disk_usage(gui_dir())
                    lines.append(f"{tr('Disk'):<8}{du.free / 1024**3:5.0f} {tr('GB')} {tr('free')}")
                except OSError:
                    pass
                lines.append(f"{tr('Cores'):<8}{physical_cores():5d}")
                text = "\n".join(lines)
            except Exception as e:
                text = str(e)
            root.after(0, lambda: sys_var.set(text))
        threading.Thread(target=work, daemon=True).start()
        root.after(5000, update_system)

    # ================= main area =================
    main = ttk.Frame(root, padding=(20, 16, 20, 14))
    main.pack(side="left", fill="both", expand=True)
    head = ttk.Frame(main)
    head.pack(fill="x")
    ttk.Label(head, text=tr("Queue"), style="Title.TLabel").pack(side="left")
    sub_var, warn_var = tk.StringVar(), tk.StringVar()
    ttk.Label(head, textvariable=sub_var, style="Muted.TLabel").pack(side="left", padx=(14, 0), pady=(4, 0))
    ttk.Label(main, textvariable=warn_var, style="Warn.TLabel", wraplength=820, justify="left").pack(anchor="w")

    # --- folder
    fbar = ttk.Frame(main)
    fbar.pack(fill="x", pady=(10, 8))
    folder_var = tk.StringVar()
    ttk.Button(fbar, text=tr("Open folder"), command=lambda: open_path(gui_dir())).pack(side="right")
    change_btn = ttk.Button(fbar, text=tr("Change folder…"))
    change_btn.pack(side="right", padx=6)
    ttk.Label(fbar, textvariable=folder_var).pack(side="left", fill="x", expand=True)

    # --- current job
    now_card = ttk.Frame(main, style="Card.TFrame", padding=(14, 10))
    now_card.pack(fill="x", pady=(0, 10))
    ttk.Label(now_card, text=tr("CURRENT JOB"), style="CardSection.TLabel").pack(anchor="w")
    now_var = tk.StringVar()
    ttk.Label(now_card, textvariable=now_var, style="Card.TLabel", justify="left", wraplength=820).pack(anchor="w")

    msg_var = tk.StringVar()
    ttk.Label(main, textvariable=msg_var, style="Info.TLabel").pack(side="bottom", anchor="w", pady=(6, 0))
    # --- controls
    ctl = ttk.Frame(main)
    ctl.pack(side="bottom", fill="x", pady=(10, 0))
    run_btn = ttk.Button(ctl, text="▶  " + tr("Start"), style="Accent.TButton")
    run_btn.pack(side="left")
    skip_btn = ttk.Button(ctl, text="⏭  " + tr("Skip"))
    skip_btn.pack(side="left", padx=6)
    stop_btn = ttk.Button(ctl, text="■  " + tr("Stop"), style="Danger.TButton")
    stop_btn.pack(side="left")
    settings_btn = ttk.Button(ctl, text=tr("Settings"))
    settings_btn.pack(side="right")
    ttk.Button(ctl, text=tr("Log"), command=lambda: open_path(os.path.join(STATE_DIR, "bot.log"))).pack(
        side="right", padx=6)

    # --- queue buttons
    qbtn = ttk.Frame(main)
    qbtn.pack(side="bottom", fill="x", pady=(8, 0))

    def selected_names():
        return [tree.set(i, "file") for i in tree.selection()]

    def need_selection():
        msg_var.set(tr("Select a row in the queue first."))

    def move(delta):
        names = selected_names()
        if not names:
            need_selection()
            return
        with manager.lock:
            es = manager.entries
            idx = sorted((i for i, e in enumerate(es) if e["name"] in names), reverse=delta > 0)
            for i in idx:
                j = i + delta
                if 0 <= j < len(es) and "running" not in (es[i]["status"], es[j]["status"]) \
                        and es[j]["name"] not in names:
                    es[i], es[j] = es[j], es[i]
        save_state()
        refresh(force=True)

    def toggle_exclude():
        names = selected_names()
        if not names:
            need_selection()
            return
        with manager.lock:
            for e in manager.entries:
                if e["name"] in names and e["status"] != "running":
                    e["status"] = "pending" if e["status"] == "excluded" else "excluded"
        save_state()
        refresh(force=True)

    def requeue():
        names = selected_names()
        if not names:
            need_selection()
            return
        d = gui_dir()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        moved = 0
        with manager.lock:
            for e in manager.entries:
                if e["name"] in names and e["status"] != "running":
                    out = out_path_for(d, e["name"])
                    if os.path.exists(out):     # otherwise the queue would treat it as computed
                        os.rename(out, f"{out}.old_{stamp}")
                        moved += 1
                    e.update(status="pending", note=tr("recompute"), energy=None)
        save_state()
        msg_var.set(tr("{n} jobs will be recomputed when the queue reaches them.", n=len(names))
                    + (" " + tr("(old .out files renamed to *.out.old_{stamp})", stamp=stamp) if moved else ""))
        refresh(force=True)

    def pick_files():
        paths = filedialog.askopenfilenames(parent=root, title=tr("Select files to compute"),
                                            initialdir=gui_dir(),
                                            filetypes=[(tr("ORCA inputs and coordinates"), "*.inp *.xyz"),
                                                       (tr("All files"), "*")])
        if paths:
            add_files(paths)

    ttk.Button(qbtn, text="+  " + tr("Add files"), style="Accent.TButton", command=pick_files).pack(side="left")
    ttk.Button(qbtn, text="↑", width=3, command=lambda: move(-1)).pack(side="left", padx=(8, 2))
    ttk.Button(qbtn, text="↓", width=3, command=lambda: move(1)).pack(side="left")
    ttk.Button(qbtn, text=tr("Exclude / include"), command=toggle_exclude).pack(side="left", padx=8)
    ttk.Button(qbtn, text=tr("Recompute"), command=requeue).pack(side="left")

    # --- queue table
    qbox = ttk.Frame(main, style="Card.TFrame", padding=1)
    qbox.pack(fill="both", expand=True)
    cols = ("n", "st", "file", "energy", "time", "note")
    tree = ttk.Treeview(qbox, columns=cols, show="headings", selectmode="extended", height=8)
    for c, title, w, anchor in (("n", "#", 40, "e"), ("st", "", 34, "center"), ("file", tr("File"), 290, "w"),
                                ("energy", tr("Energy, Eh"), 140, "e"), ("time", tr("Time"), 110, "e"),
                                ("note", tr("Note"), 250, "w")):
        tree.heading(c, text=title)
        tree.column(c, width=w, anchor=anchor, stretch=c in ("file", "note"))
    tree.tag_configure("done", background=t["row_done"])
    tree.tag_configure("failed", background=t["row_failed"])
    tree.tag_configure("running", background=t["row_running"])
    tree.tag_configure("excluded", foreground=t["row_excluded"])
    sb = ttk.Scrollbar(qbox, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    tree.pack(side="left", fill="both", expand=True)
    sb.pack(side="left", fill="y")
    tree.bind("<<TreeviewSelect>>", lambda e: update_preview())
    if dnd:
        ttk.Label(main, text=tr("Drag .inp or .xyz files into the window to add them."),
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0), before=qbtn)

    # ================= actions =================
    def add_files(paths):
        d = gui_dir()
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            return
        clash = [p for p in paths if os.path.exists(os.path.join(d, os.path.basename(p)))
                 and os.path.abspath(p) != os.path.join(d, os.path.basename(p))]
        overwrite = True
        if clash:
            overwrite = messagebox.askyesno(
                "ORCA Queue", tr("{n} of these files already exist in the folder ({first}…).\nReplace them?",
                                 n=len(clash), first=os.path.basename(clash[0])), parent=root)
        inps, xyzs, other, errs = [], [], [], []
        running = manager.current["name"] if manager.is_running and manager.current else None
        for p in paths:
            name = os.path.basename(p)
            target = os.path.join(d, name)
            if name == running:
                errs.append(tr("{name} is being computed right now", name=name))
                continue
            try:
                if os.path.abspath(p) != target and (overwrite or not os.path.exists(target)):
                    shutil.copy2(p, target)
            except Exception as e:
                errs.append(f"{name}: {e}")
                continue
            low = name.lower()
            if low.endswith(".inp"):
                inps.append(name)
            elif low.endswith(".xyz") and not low.endswith("_trj.xyz"):
                xyzs.append(name)
            else:
                other.append(name)
        if inps:
            with manager.lock:          # replaced inputs are pending again
                for e in manager.entries:
                    if e["name"] in inps and e["status"] not in ("running", "pending"):
                        e.update(status="pending", note=tr("replaced on the computer"), energy=None)
            if manager.is_running:
                add_to_queue(inps)
            else:
                prepare_queue(d, reset=False)
            save_state()
            notify(tr("Inputs added on the computer ({n}): ", n=len(inps)) + ", ".join(code(n) for n in inps[:10]))
        parts = []
        if inps:
            parts.append(tr("inputs queued: {n}", n=len(inps)))
        if other:
            parts.append(tr("copied only: {n}", n=len(other)))
        if errs:
            parts.append(tr("failed: {list}", list="; ".join(errs[:3])))
        msg_var.set(" · ".join(parts))
        refresh(force=True)
        if xyzs:
            gen_dialog(root, d, xyzs, on_done=lambda res: refresh(force=True))

    def change_dir():
        if manager.is_running:
            messagebox.showinfo("ORCA Queue", tr("The folder cannot be changed while the queue is running."),
                                parent=root)
            return
        p = filedialog.askdirectory(parent=root, initialdir=manager.work_dir, title=tr("Job folder"))
        if p:
            manager.work_dir = p
            save_state()
            refresh(force=True)

    def run_action():
        d = gui_dir()
        res = start_queue_in(d)
        msg_var.set(_noemoji_vs(strip_html(res).replace(d, short_path(d, 50)).replace("\n", "  ·  ")))
        if manager.is_running:
            notify("▶ " + tr("Queue started from the computer"))
        refresh(force=True)
        root.after(300, update_now)

    def stop_action():
        if manager.is_running and messagebox.askyesno(tr("Stop"), tr("Stop the whole queue?"), parent=root):
            request_stop()
            notify("⏹ " + tr("Queue stopped from the computer."), "alert")

    def skip_action():
        if manager.is_running and messagebox.askyesno(
                tr("Skip"), tr("Abort the current job and continue with the next one?"), parent=root):
            notify(request_skip() + " " + tr("(from the computer)"))

    def settings_action():
        old = (TELEGRAM_TOKEN, LANG)
        if setup_dialog(root) and (TELEGRAM_TOKEN, LANG) != old:
            text = tr("The bot must restart to apply the new settings.")
            if manager.is_running:
                text += "\n" + tr("The running ORCA job will be stopped; the queue resumes after the restart.")
            if messagebox.askyesno(tr("Restart"), text + "\n" + tr("Restart now?"), parent=root):
                restart_self()

    change_btn.configure(command=change_dir)
    run_btn.configure(command=run_action)
    stop_btn.configure(command=stop_action)
    skip_btn.configure(command=skip_action)
    settings_btn.configure(command=settings_action)
    tree.bind("<Double-1>", lambda e: open_path(os.path.join(gui_dir(), tree.set(tree.focus(), "file")))
              if tree.focus() else None)

    # ================= refresh =================
    last_rows = {"rows": None}

    def refresh(force=False):
        d = gui_dir()
        if not manager.is_running and os.path.isdir(d):
            prepare_queue(d, reset=False)
        with manager.lock:
            es = [dict(e) for e in manager.entries] if manager.run_dir == d else []
        rows = []
        for i, e in enumerate(es, 1):
            st = e["status"]
            note = e.get("note") or ""
            if st == "pending" and orca_finished_ok(out_path_for(d, e["name"])):
                icon, tag, note = "✓", "done", note or tr("already computed; will be skipped")
            else:
                icon = {"pending": "·", "running": "▶", "done": "✓", "failed": "✗", "skipped": "✓",
                        "cancelled": "⏭", "excluded": "–"}.get(st, "?")
                tag = {"done": "done", "skipped": "done", "failed": "failed", "running": "running",
                       "excluded": "excluded", "cancelled": "failed"}.get(st, "")
            if st == "running" and manager.current_out:
                p = parser_for(manager.current_out)
                note = (tr("cycle {n}", n=p.cycle) if p.cycle else tr("running")) + \
                    (" · " + tr("frequencies") if p.stage == "freq" else "")
            energy = f"{e['energy']:.6f}" if e.get("energy") is not None else ""
            if st == "running":
                tm = fmt_dur(time.time() - manager.start_time)
            else:
                tm = fmt_dur(e["elapsed"]) if e.get("elapsed") else ""
            rows.append((str(i), icon, e["name"], energy, tm, note, tag))
        if force or rows != last_rows["rows"]:
            sel = set(selected_names())
            tree.delete(*tree.get_children())
            for r in rows:
                iid = tree.insert("", "end", values=r[:6], tags=(r[6],) if r[6] else ())
                if r[2] in sel:
                    tree.selection_add(iid)
            last_rows["rows"] = rows
        folder_var.set(short_path(d, 56) + ("   ·   " + tr("queue running") if manager.is_running else ""))

    def update_now():
        try:
            lines = strip_html(status_text()).split("\n")
            lines = [l for l in lines[1:] if not l.startswith(tr("Folder: {dir}", dir="").strip())
                     and "/run" not in l]
            now_var.set(_noemoji_vs("\n".join(lines)) or tr("Idle"))
        except Exception as e:
            now_var.set(tr("Error: {err}", err=e))

    def tick():
        sub_var.set(f"Telegram @{bot_name}  ·  ORCA {short_path(ORCA_PATH, 50) or tr('not found')}")
        probs = env_problems()
        if ConflictHandler.conflict_since:
            probs.insert(0, tr("This bot is also running on another computer; each machine needs its own bot."))
        warn_var.set("\n".join("⚠ " + p for p in probs))
        update_now()
        try:
            refresh()
            update_preview()
        except Exception as e:
            log.warning("refresh: %s", e)
        if manager.is_running:
            run_btn.state(["disabled"]); skip_btn.state(["!disabled"]); stop_btn.state(["!disabled"])
            change_btn.state(["disabled"])
        else:
            run_btn.state(["!disabled"]); skip_btn.state(["disabled"]); stop_btn.state(["disabled"])
            change_btn.state(["!disabled"])
        root.after(2000, tick)

    # ================= drag and drop =================
    if dnd:
        def on_drop(event):
            add_files(root.tk.splitlist(event.data))
            return event.action

        def register(w):
            try:
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", on_drop)
            except Exception:
                pass
            for ch in w.winfo_children():
                register(ch)
        register(root)

    def on_closing():
        text = tr("Close ORCA Queue? The bot will stop responding in Telegram.")
        if manager.is_running:
            text = tr("A job is running. ORCA will be stopped and the queue resumes on the next start. Close?")
        if not messagebox.askyesno(tr("Quit"), text, parent=root):
            return
        shutdown(tr("window closed"))
        os._exit(0)

    root.protocol("WM_DELETE_WINDOW", on_closing)
    tick()
    update_system()
    root.mainloop()


# ============================================================
# STARTUP
# ============================================================
_lock_fd = None


def acquire_single_instance():
    """Prevents a second bot instance on this computer (it would cause a 409 conflict)."""
    global _lock_fd
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(os.path.join(STATE_DIR, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.set_inheritable(fd, False)  # ORCA must not inherit the lock
    _lock_fd = fd
    return True


def setup_logging():
    os.makedirs(STATE_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(os.path.join(STATE_DIR, "bot.log"), maxBytes=1_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stderr and sys.stderr.isatty() or not os.environ.get("DISPLAY"):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def main():
    parser = argparse.ArgumentParser(description="ORCA queue manager via Telegram")
    parser.add_argument("--no-gui", action="store_true", help="run without a window (ssh, systemd)")
    parser.add_argument("--setup", action="store_true", help="open the setup window")
    parser.add_argument("--version", action="version", version=f"orca-bot {__version__}")
    opts = parser.parse_args()

    setup_logging()
    gui = not opts.no_gui and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

    def fail(text):
        log.error(text)
        if gui:
            gui_message("error", "ORCA Queue", text)
        raise SystemExit(text)

    if not acquire_single_instance():
        if gui:
            gui_message("info", "ORCA Queue", tr("ORCA Queue is already running on this computer.\n"
                                                 "(If it runs as a service, control it from Telegram.)"))
        raise SystemExit(tr("ORCA Queue is already running on this computer."))

    if opts.setup or not (TELEGRAM_TOKEN and CHAT_ID):
        if not gui:
            fail(tr("The bot is not configured. Run it with a window (python3 orca_bot.py --setup) "
                    "or fill in {file}:", file=CONFIG_FILE) + "\nORCA_BOT_TOKEN=...\nORCA_BOT_CHAT_ID=...")
        if not setup_dialog():
            raise SystemExit(0)

    bot_name = "?"
    try:
        bot_name = bot.get_me().username
    except ApiTelegramException as e:
        if getattr(e, "error_code", None) in (401, 404):
            if gui and gui_message("yesno", "ORCA Queue", tr("Telegram rejected the token. Open the setup?")) \
                    and setup_dialog():
                os.execv(sys.executable, [sys.executable] + sys.argv)
            fail(tr("Telegram rejected the bot token (401). Check ORCA_BOT_TOKEN."))
        log.warning("get_me: %s", e)
    except Exception as e:
        log.warning("No connection to Telegram (%s); the bot will keep retrying.", e)

    try:  # is the same bot running on another machine?
        bot.get_updates(offset=-1, limit=1, timeout=0)
    except ApiTelegramException as e:
        if getattr(e, "error_code", None) == 409:
            text = tr("This bot is already running on another computer (Telegram: 409 Conflict).\n"
                      "Each computer needs its own bot: create one in @BotFather and enter it in the setup.")
            if not gui:
                fail(text)
            if not gui_message("yesno", "ORCA Queue", text + "\n\n" + tr("Start anyway?")):
                raise SystemExit(1)
    except Exception:
        pass

    log.info("ORCA Queue %s @%s on %s | ORCA: %s | state: %s",
             __version__, bot_name, MACHINE, ORCA_PATH, STATE_PATH)
    if CHAT_ID < 0 and not ALLOWED_USERS:
        log.warning("ORCA_BOT_CHAT_ID is a group but ORCA_BOT_USERS is empty: no one can send commands. "
                    "Add ORCA_BOT_USERS=<your id>[,<id>…] to %s", CONFIG_FILE)
    running = load_state()

    def on_signal(signum, _frame):
        shutdown(signal.Signals(signum).name)
        os._exit(0)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    set_bot_commands()

    hello = (tr("ORCA Queue {v} is online. ORCA: {path}", v=__version__, path=code(ORCA_PATH or tr("not found")))
             + "\n" + tr("Defaults: {n} cores × {mc} MB. /help lists the commands",
                         n=manager.settings['nprocs'], mc=manager.settings['maxcore']))
    for p in env_problems():
        hello += f"\n⚠️ {esc(p)}"
    if CHAT_ID < 0 and not ALLOWED_USERS:
        hello += "\n⚠️ " + tr("This is a group and ORCA_BOT_USERS is empty, so no one can send commands yet.")
    notify(hello, "alert")
    threading.Thread(target=setup_bot_profile, daemon=True).start()
    threading.Thread(target=ticker, daemon=True).start()
    resume_after_restart(running)

    def polling():
        bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True)

    if gui:
        threading.Thread(target=polling, daemon=True).start()
        local_gui(bot_name)
    else:
        polling()


if __name__ == "__main__":
    main()
