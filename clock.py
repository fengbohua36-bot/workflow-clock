"""Environment-timer dispatcher. No target account credentials are used here."""

import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

BEIJING = dt.timezone(dt.timedelta(hours=8))
FIRST = dt.time(20, 35)
END = dt.time(23, 0)
HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
KINDS = {"probe", "bootstrap", "daily", "retry"}


def now():
    return dt.datetime.now(BEIJING)


def validate_day(value):
    try:
        day = dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid nominal date") from None
    if day.isoformat() != value:
        raise ValueError("Nominal date must be YYYY-MM-DD")
    return day


def target(day, retry_minutes=0):
    if retry_minutes not in (0, 60, 120):
        raise ValueError("Invalid retry interval")
    return dt.datetime.combine(day, FIRST, tzinfo=BEIJING) + dt.timedelta(minutes=retry_minutes)


def align(day, retry_minutes=0, get_now=now, sleep=time.sleep):
    due = target(day, retry_minutes)
    current = get_now().astimezone(BEIJING)
    if current.date() != day or current.time() > END:
        raise ValueError("Timer is outside its nominal day or past the submission deadline")
    remaining = (due - current).total_seconds()
    if remaining > 10 * 60:
        raise ValueError("Protection timer released too early; refusing long runner standby")
    while remaining > 0:
        sleep(min(60, remaining))
        current = get_now().astimezone(BEIJING)
        if current.date() != day or current.time() > END:
            raise ValueError("Deadline passed while aligning the timer")
        remaining = (due - current).total_seconds()
    return due


def api(path, body=None):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid clock repository")
    if not path.startswith("repos/" + repository + "/actions/"):
        raise ValueError("API target is outside the clock repository")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError("Clock workflow token is missing")
    encoded = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request("https://api.github.com/" + path, data=encoded)
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", "daily-workflow-clock")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Clock API returned HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError("Clock API connection failed") from None
    return json.loads(data) if data else {}


def enqueue(day, kind, probe_round="first"):
    name = f"clock {day.isoformat()} {kind} {probe_round}"
    base = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/workflows/clock.yml"
    pending = api(base + "/runs?event=workflow_dispatch&per_page=100")
    if any(run.get("display_title") == name and run.get("status") in {"queued", "requested", "waiting", "pending", "in_progress"} for run in pending.get("workflow_runs", [])):
        print("Matching future timer already exists.")
        return
    api(base + "/dispatches", {"ref":"main", "inputs":{"day":day.isoformat(), "kind":kind, "probe_round":probe_round}})
    print("Next protected timer queued.")


def command(arguments, *, env=None, cwd=None, text_input=None):
    try:
        result = subprocess.run(arguments, input=text_input, capture_output=True, text=True, env=env, cwd=cwd, timeout=90)
    except OSError:
        raise RuntimeError("Could not start a required clock command") from None
    if result.returncode:
        raise RuntimeError(f"{Path(arguments[0]).name} failed (exit {result.returncode})")
    return result.stdout


@contextlib.contextmanager
def isolated_agent(private_key):
    clean_env = os.environ.copy()
    for name in ("CLOCK_SSH_KEY", "GITHUB_TOKEN", "GH_TOKEN"):
        clean_env.pop(name, None)
    output = command(["ssh-agent", "-s"], env=clean_env)
    socket = re.search(r"SSH_AUTH_SOCK=([^;\n]+)", output)
    pid = re.search(r"SSH_AGENT_PID=(\d+)", output)
    if not socket or not pid:
        raise RuntimeError("Could not start an isolated SSH agent")
    env = dict(clean_env, SSH_AUTH_SOCK=socket.group(1), SSH_AGENT_PID=pid.group(1))
    try:
        # Secrets supplied from Windows can contain CRLF; OpenSSH expects LF.
        canonical_key = private_key.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"
        command(["ssh-add", "-"], env=env, text_input=canonical_key)
        yield env
    finally:
        subprocess.run(["ssh-agent", "-k"], env=env, capture_output=True, timeout=10)


def push_signal(day, mode):
    repo_url = os.environ.get("CLOCK_REPO_URL", "")
    private_key = os.environ.get("CLOCK_SSH_KEY", "")
    if not re.fullmatch(r"git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git", repo_url):
        raise ValueError("Invalid private repository address")
    if not private_key or mode not in {"auto", "status"}:
        raise ValueError("Missing deploy key or invalid trigger mode")
    marker = {"version":1, "nominal_day":day.isoformat(), "mode":mode, "sent_at":now().isoformat(timespec="microseconds")}
    with tempfile.TemporaryDirectory(prefix="daily-clock-") as directory, isolated_agent(private_key) as env:
        root = Path(directory)
        known_hosts = root / "known_hosts"
        known_hosts.write_text(HOST_KEY, encoding="utf-8")
        env["GIT_SSH_COMMAND"] = "ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentityFile=none -o ConnectTimeout=20 -o UserKnownHostsFile=" + shlex.quote(str(known_hosts))
        repo = root / "repo"
        command(["git", "clone", "--depth", "1", "--branch", "main", "--single-branch", repo_url, str(repo)], env=env)
        command(["git", "config", "user.name", "daily-workflow-clock"], cwd=repo, env=env)
        command(["git", "config", "user.email", "clock@users.noreply.github.com"], cwd=repo, env=env)
        signal = repo / "clock" / "dispatch.json"
        signal.parent.mkdir(parents=True, exist_ok=True)
        signal.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        command(["git", "add", "--", "clock/dispatch.json"], cwd=repo, env=env)
        command(["git", "commit", "-m", "Trigger the private scheduled workflow"], cwd=repo, env=env)
        command(["git", "push", "origin", "HEAD:main"], cwd=repo, env=env)
    print("Private workflow trigger sent. This is not confirmation of task completion.")


def main():
    kind = os.environ.get("CLOCK_KIND", "")
    day = validate_day(os.environ.get("CLOCK_DAY", ""))
    if kind not in KINDS:
        raise ValueError("Invalid clock operation")
    if kind == "probe":
        if day != now().date():
            raise ValueError("Probe must use today's date")
        round_name = os.environ.get("CLOCK_PROBE_ROUND", "first")
        if round_name == "first":
            enqueue(day, "probe", "last")
            push_signal(day, "status")
        elif round_name != "last":
            raise ValueError("Invalid probe round")
        print("Protected timer probe completed at " + now().isoformat(timespec="seconds"))
        return
    retry = int(os.environ.get("CLOCK_RETRY_MINUTES", "0")) if kind == "retry" else 0
    align(day, retry)
    continuation_failed = False
    try:
        enqueue(day + dt.timedelta(days=1), "daily")
    except (ValueError, RuntimeError):
        # A failed continuation must not prevent today's target task. Retries
        # can re-check the idempotent future queue as well as the target signal.
        continuation_failed = True
    push_signal(day, "auto")
    if continuation_failed:
        raise RuntimeError("Target triggered but the next timer could not be confirmed")


if __name__ == "__main__":
    try:
        main()
    except subprocess.TimeoutExpired:
        print("Clock command timed out; no successful target task is claimed.")
        raise SystemExit(1)
    except (ValueError, RuntimeError) as error:
        # These errors contain operation names/status codes only; subprocess
        # stderr and argument lists remain private (they can name the target).
        print("Clock operation failed: " + str(error))
        raise SystemExit(1)
