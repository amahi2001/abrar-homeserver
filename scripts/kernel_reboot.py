"""Only reboot a healthy, idle host into the exact pending kernel."""

from contextlib import ExitStack
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
updater = runpy.run_path(str(HERE / "system-update.py"))
headroom = updater["headroom_maintenance"]
fleet = runpy.run_path(str(HERE / "fleet-state.py"))
STATE = Path("/var/lib/nixos-updates")


def run(*args, timeout=20):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def check_target(state=STATE, current=Path("/run/current-system"),
                 booted=Path("/run/booted-system"), profile=Path("/nix/var/nix/profiles/system"),
                 grub=Path("/boot/grub/grub.cfg")):
    marker = state / "reboot-required"
    target = current.resolve(strict=True)
    if profile.resolve(strict=True) != target:
        raise RuntimeError("running and default generations differ")
    kernel = (target / "kernel").resolve(strict=True)
    running = (booted / "kernel").resolve(strict=True)
    if kernel == running:
        marker.unlink(missing_ok=True)
        return False
    receipt = json.loads(marker.read_text())
    if receipt != {"booted_kernel": str(running), "deployed_kernel": str(kernel)}:
        raise RuntimeError("stale kernel marker")
    if not (target / "init").is_file() or not (target / "initrd").resolve(strict=True).is_file():
        raise RuntimeError("incomplete boot files")
    lines = grub.read_text().splitlines()
    linux = next((s.split() for s in lines if s.lstrip().startswith("linux ")), [])
    initrd = next((s.split() for s in lines if s.lstrip().startswith("initrd ")), [])
    if ("set default=0" not in {s.strip() for s in lines}
            or len(linux) < 3 or not linux[1].endswith(str(kernel)) or f"init={target}/init" not in linux
            or not initrd or not initrd[-1].endswith(str((target / "initrd").resolve()))
            or "next_entry=" in run("grub-editenv", str(grub.with_name("grubenv")), "list")):
        raise RuntimeError("unexpected GRUB boot entry")
    return True


def web_traffic():
    # HTTPS includes long-lived idle WebSockets. Sample transfer counters
    # instead of requiring all of those connections to disappear.
    result = {}
    for line in run("ss", "-HntOi", "state", "established", "( sport = :443 or sport = :80 )").splitlines():
        rx, tx, local, peer, stats = line.split(maxsplit=4)
        if int(rx) or int(tx):
            raise RuntimeError("pending web traffic")
        counters = re.findall(r"\bbytes_(?:acked|received):(\d+)", stats)
        if not counters:
            raise RuntimeError("unknown web traffic")
        result[local, peer] = sum(map(int, counters))
    return result


def check_idle():
    # Do not infer that an SSH connection without a terminal is idle.
    if run("ss", "-Hnt", "state", "established",
           "( sport = :22 or sport = :13389 or sport = :18006 or sport = :8096 or sport = :9119 )"):
        raise RuntimeError("remote sessions are connected")
    if any(s["tty"] or s["seat"] for s in json.loads(run("loginctl", "list-sessions", "--json=short"))):
        raise RuntimeError("local session present")
    if json.loads(run("smbstatus", "--json"))["open_files"]:
        raise RuntimeError("Samba files open")
    changing = json.loads(run("systemctl", "list-units", "--output=json",
                              "--state=activating,deactivating", "--type=service"))
    if any(unit["unit"] != "nixos-kernel-reboot.service" for unit in changing):
        raise RuntimeError("service transition in progress")
    updater["require_hermes_idle"](lambda args: run(*args, timeout=55))
    web = json.loads(run("curl", "-fsS", "--max-time", "8", "http://127.0.0.1:8787/health?deep=1"))
    if web["status"] != "ok" or web["active_runs"] != 0 or web["active_streams"] != 0:
        raise RuntimeError("WebUI work active")
    if set(fleet["dev_containers"]()) != {"token-eye"}:
        raise RuntimeError("development boxes running")
    if headroom.owner_action("probe") is None:
        raise RuntimeError("cannot establish Codex idleness")
    return web_traffic()


def check_runners(guards=None):
    runner = fleet["runners"]()
    repos = json.loads(os.environ["RUNNER_REPOSITORIES"])
    if not isinstance(repos, list) or not repos:
        raise RuntimeError("missing runner inventory")
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "github-token"
    os.environ["GH_TOKEN"] = credential.read_text().strip()
    try:
        for repo in repos:
            if guards is not None:
                if guards.enter_context(runner.idle_listener(repo)) is None:
                    raise RuntimeError("runner dispatch busy or unknown")
                continue
            status = runner.registered(repo)
            if status.get("status") != "online" or status.get("busy") is not False:
                raise RuntimeError("runner offline or busy")
            names = [name for _, name in runner.processes(repo)]
            if "Runner.Worker" in names or names.count("Runner.Listener") != 1:
                raise RuntimeError("runner work active or unknown")
    finally:
        del os.environ["GH_TOKEN"]


def overnight():
    return 2 <= datetime.now().hour < 5 and float(Path("/proc/uptime").read_text().split()[0]) >= 1800


def attempt(reboot, lock_dir=Path("/run/lock")):
    if reboot and not overnight():
        raise RuntimeError("outside overnight window or recently booted")
    with ExitStack() as stack:
        for name in ("nixos-flake-update", "hermes-mcp-update", "host-deployment"):
            lock = stack.enter_context((lock_dir / f"{name}.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not check_target():
            return
        before = check_idle()
        run("systemctl", "is-system-running", "--quiet")
        run("system-update", "--check", timeout=90)
        tailnet = json.loads(run("tailscale", "status", "--json"))
        if tailnet["BackendState"] != "Running" or tailnet["Self"]["Online"] is not True:
            raise RuntimeError("tailnet unavailable")
        check_runners()
        time.sleep(15)
        # Keep dispatch frozen through the reboot request. The stack releases
        # every acquired listener if another check defers or shutdown fails.
        check_runners(stack if reboot else None)
        after = check_idle()
        if any(count - before.get(conn, 0) > 65536 for conn, count in after.items()):
            raise RuntimeError("active web transfer")
        if reboot and overnight() and check_target():
            print("Rebooting idle host for verified kernel update", flush=True)
            run("systemctl", "--check-inhibitors=yes", "reboot")
        elif not reboot:
            print("Kernel reboot checks passed, no reboot requested")


if __name__ == "__main__":
    def interrupted(signum, frame):
        raise RuntimeError("interrupted during preflight")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        attempt(sys.argv[1:] == ["--reboot"])
    except (BlockingIOError, headroom.Busy):
        print("Kernel reboot deferred: maintenance or clients active")
    except Exception as error:
        # Never journal credentials, session data, or command output.
        reason = str(error) if type(error) is RuntimeError else type(error).__name__
        print(f"Kernel reboot deferred: {reason}")
        if not isinstance(error, RuntimeError):
            sys.exit(1)
