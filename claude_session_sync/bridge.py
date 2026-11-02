"""Bridge between a Claude Code session (Claude Desktop) and a Codex thread (Codex / ChatGPT desktop app).

Claude -> Codex   `ask-codex`  resumes one named Codex thread with `codex exec resume <id>` and returns its answer.
Codex  -> Claude  `to-claude`  drops a message into a mailbox file; the Claude session reads it with
                  `inbox --watch` run under Claude Code's Monitor tool, which wakes the session when mail arrives.
                  (A session open in Claude Desktop cannot be written to from outside without risking its transcript,
                  so Claude pulls instead of being pushed to.)

Nothing here touches Claude's session store or either transcript directly; Codex is driven only through its own CLI.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time

from .common import ToolError, iso_now
from .state import State

CREATE_NO_WINDOW = 0x08000000
BUSY_SECONDS = 20          # a rollout written this recently is probably mid-turn
MAX_MESSAGE = 60_000


def _codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def bridge_dir(state: State) -> str:
    d = os.path.join(state.root, "bridge")
    os.makedirs(d, exist_ok=True)
    return d


# ---- finding codex ---------------------------------------------------------------------------------------------

def find_codex() -> str:
    """codex.exe: CODEX_EXE, PATH, the copy the Codex app runs from %LOCALAPPDATA%\\OpenAI\\Codex\\bin, the package."""
    env = os.environ.get("CODEX_EXE")
    if env and os.path.exists(env):
        return env
    w = shutil.which("codex")
    if w:
        return w
    la = os.environ.get("LOCALAPPDATA") or ""
    hits = glob.glob(os.path.join(la, "OpenAI", "Codex", "bin", "*", "codex.exe"))
    hits += glob.glob(os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "WindowsApps",
                                   "OpenAI.Codex_*", "app", "resources", "codex.exe"))
    hits = [h for h in hits if os.path.exists(h)]
    if not hits:
        raise ToolError("Could not find codex.exe. Install the Codex app, or set CODEX_EXE to its path.")
    return max(hits, key=os.path.getmtime)


# ---- codex threads (read-only) -----------------------------------------------------------------------------------

def _db():
    p = os.path.join(_codex_home(), "state_5.sqlite")
    if not os.path.exists(p):
        raise ToolError(f"Codex database not found: {p}")
    return sqlite3.connect("file:" + p.replace("\\", "/") + "?mode=ro", uri=True)


def codex_threads(query: str | None = None, limit: int = 30) -> list[dict]:
    q = (query or "").strip().lower()
    out = []
    con = _db()
    try:
        rows = con.execute("select id,title,cwd,updated_at,archived,rollout_path from threads "
                           "order by updated_at desc").fetchall()
    finally:
        con.close()
    for tid, title, cwd, upd, arch, rp in rows:
        if arch or (q and q not in (title or "").lower() and not tid.startswith(q)):
            continue
        ts = upd / 1000 if upd and upd > 1e11 else upd
        try:
            age = time.time() - os.path.getmtime(rp)
        except (OSError, TypeError):
            age = None
        out.append({"id": tid, "title": (title or "").strip(), "cwd": (cwd or "").replace("\\\\?\\", ""),
                    "updated": ts, "rollout": rp, "seconds_since_write": age})
        if len(out) >= limit:
            break
    return out


def resolve_thread(ref: str) -> dict:
    """Exact id, unique id prefix, or unique title text. Never guesses between several matches."""
    ref = ref.strip()
    cands = codex_threads(ref, limit=200)
    exact = [t for t in cands if t["id"] == ref or t["title"].lower() == ref.lower()]
    hits = exact or cands
    if not hits:
        raise ToolError(f"No Codex thread matches '{ref}'. Run: bridge codex-list")
    if len(hits) > 1:
        raise ToolError(f"'{ref}' matches {len(hits)} Codex threads; pass the id of one:\n" +
                        "\n".join(f"  {t['id']}  {t['title'][:70]}" for t in hits[:8]))
    return hits[0]


# ---- settings -------------------------------------------------------------------------------------------------------

def get_settings(state: State) -> dict:
    return state._load(state.config_path, {}).get("bridge", {})


def set_settings(state: State, **kv) -> dict:
    cfg = state._load(state.config_path, {})
    b = cfg.setdefault("bridge", {})
    b.update({k: v for k, v in kv.items() if v is not None})
    state._save(state.config_path, cfg)
    return b


# ---- Claude -> Codex ------------------------------------------------------------------------------------------------

def _frame(sender: str, text: str) -> str:
    return (f"[claude-session-sync bridge] This request comes from the Claude Code session \"{sender}\", started by the "
            "same user. Your final answer is returned to that session automatically, so just answer it. Do the "
            "work as you normally would, and ask the user before anything destructive or irreversible.\n\n" + text)


def _append(path: str, obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with open(path, "ab") as f:                       # append mode: one write per line
        f.write(line.encode("utf-8"))


def ask_codex(state: State, text: str, to: str | None = None, sender: str = "Claude Code session",
              allow_edits: bool = False, timeout: int = 900, force: bool = False, log=print) -> dict:
    if not text.strip():
        raise ToolError("empty message")
    if len(text) > MAX_MESSAGE:
        raise ToolError(f"message too long ({len(text)} > {MAX_MESSAGE} characters)")
    ref = to or get_settings(state).get("codex_target")
    if not ref:
        raise ToolError("No Codex thread given. Use --to <title or id>, or set a default with: bridge set-codex <title or id>")
    t = resolve_thread(ref)
    age = t["seconds_since_write"]
    if age is not None and age < BUSY_SECONDS and not force:
        raise ToolError(f"Codex thread '{t['title'][:50]}' was written {age:.0f}s ago, so it is probably mid-turn. "
                        "Wait for it to finish and send again (or add --force).")
    codex = find_codex()
    cwd = t["cwd"] if t["cwd"] and os.path.isdir(t["cwd"]) else None
    fd, out = tempfile.mkstemp(prefix="cssync-codex-", suffix=".txt")
    os.close(fd)
    mode = "workspace-write" if allow_edits else "read-only"
    cmd = [codex, "exec", "resume", "--skip-git-repo-check", "-c", f'sandbox_mode="{mode}"',
           "-o", out, "--json", t["id"], "-"]
    log(f"-> Codex thread '{t['title'][:60]}' ({t['id'][:8]}), sandbox {mode} ...")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=_frame(sender, text), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=cwd, creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ToolError(f"Codex did not finish within {timeout}s. It may still be working; check the Codex app.")
    try:
        with open(out, "r", encoding="utf-8", errors="replace") as f:
            reply = f.read().strip()
    except OSError:
        reply = ""
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    if p.returncode != 0 or not reply:
        tail = (p.stderr or "").strip().splitlines()[-3:]
        raise ToolError(f"Codex returned no answer (exit {p.returncode}). " + " | ".join(tail))
    secs = round(time.time() - t0, 1)
    _append(os.path.join(bridge_dir(state), "log.jsonl"),
            {"ts": iso_now(), "dir": "claude->codex", "thread": t["id"], "title": t["title"], "seconds": secs,
             "sandbox": mode, "message": text[:2000], "reply": reply[:4000]})
    return {"thread": t["id"], "title": t["title"], "reply": reply, "seconds": secs}


# ---- Codex -> Claude (mailbox) ---------------------------------------------------------------------------------------

def _box(state: State) -> str:
    return os.path.join(bridge_dir(state), "to-claude.jsonl")


def _count_lines(path: str) -> int:
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def post_to_claude(state: State, text: str, sender: str = "Codex") -> dict:
    if not text.strip():
        raise ToolError("empty message")
    if len(text) > MAX_MESSAGE:
        raise ToolError(f"message too long ({len(text)} > {MAX_MESSAGE} characters)")
    msg = {"n": _count_lines(_box(state)) + 1, "ts": iso_now(), "from": sender, "text": text}
    _append(_box(state), msg)
    return msg


def read_inbox(state: State, mark_read: bool = True) -> list[dict]:
    cur = os.path.join(bridge_dir(state), "to-claude.cursor")
    try:
        with open(cur) as f:
            done = int(f.read().strip() or 0)
    except (OSError, ValueError):
        done = 0
    msgs, last = [], done
    try:
        with open(_box(state), "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f, 1):
                if i > done and line.strip():
                    try:
                        msgs.append(json.loads(line))
                    except ValueError:
                        msgs.append({"n": i, "from": "?", "ts": "", "text": line.strip()})
                    last = i
    except OSError:
        pass
    if mark_read and msgs:
        with open(cur, "w") as f:
            f.write(str(last))
    return msgs


def fmt_message(m: dict) -> str:
    return f"CODEX MESSAGE #{m['n']} from {m['from']} at {m['ts']}: " + " ".join(str(m["text"]).split())


def watch_inbox(state: State, poll: float = 2.0) -> None:
    """One line per message, flushed at once: meant for Claude Code's Monitor tool."""
    while True:
        for m in read_inbox(state):
            print(fmt_message(m), flush=True)
        time.sleep(poll)
