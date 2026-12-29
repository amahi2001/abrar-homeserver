"""Release the supervised dev shell only for an idle maintenance window."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import pwd
import runpy
import subprocess
import sys
import time


class Busy(RuntimeError):
    pass


def connected(tables):
    # The bridge forwards to the listeners in the project's network namespace.
    # Include handshakes and closing clients. TIME_WAIT owns no live socket.
    listeners = set()
    ports = {8787, 8788}
    for row in tables.splitlines():
        fields = row.split()
        if fields[0] == "sl":
            continue
        port = int(fields[1].split(":")[-1], 16)
        if port in ports:
            if fields[3] == "0A":
                listeners.add(port)
            elif fields[3] != "06":
                return True
    return listeners != ports


def probe(updater, command, service):
    state = command("systemctl", "--user", "show", "-p", "ActiveState", "--value", service).stdout.strip()
    if state == b"inactive":
        return None
    if state != b"active" or updater.pending.exists():
        raise Busy
    box = updater.box_ready()
    baseline = updater.routes()
    if not updater.healthy(baseline, baseline):
        raise Busy
    require_idle(box, command)
    return baseline


def require_idle(box, command):
    refresh = runpy.run_path(str(Path(__file__).with_name("codex-app-server-refresh.py")))
    socket = Path.home() / ".codex/app-server-control/app-server-control.sock"
    with closing(refresh["Rpc"](socket)) as rpc:
        for delay in (0, 3):
            time.sleep(delay)
            if not refresh["server_idle"](rpc):
                raise Busy
            tables = command("docker", "exec", box, "cat", "/proc/net/tcp", "/proc/net/tcp6")
            if connected(tables.stdout.decode()):
                raise Busy


def owner_action(action, baseline=None):
    # Run every RPC, Docker probe and user-manager operation as the owner,
    # without inheriting root's runner token or the service credentials path.
    user = pwd.getpwnam("amahi")
    identity = {}
    if os.geteuid() == 0:
        identity = dict(user=user.pw_uid, group=user.pw_gid,
                        extra_groups=os.getgrouplist(user.pw_name, user.pw_gid))
    env = {"HOME": user.pw_dir, "XDG_RUNTIME_DIR": f"/run/user/{user.pw_uid}",
           "PATH": "/run/wrappers/bin:/run/current-system/sw/bin",
           "PYTHONPATH": str(Path(__file__).resolve().parent)}
    try:
        result = subprocess.run([os.environ["HEADROOM_PYTHON"], "-P", __file__, action],
                                cwd=user.pw_dir, env=env, **identity, timeout=130,
                                input=json.dumps(baseline), text=True, capture_output=True)
    except subprocess.TimeoutExpired:
        if action == "probe":
            raise Busy("Headroom idle check timed out. Postponing maintenance.") from None
        raise
    if result.returncode == 75:
        raise Busy("Headroom clients or Codex work active. Postponing maintenance.")
    if result.returncode and action == "probe":
        raise Busy("Cannot verify Headroom and Codex are idle. Postponing maintenance.")
    if result.returncode:
        raise RuntimeError(f"Headroom {action} failed. Inspect the user service.")
    return json.loads(result.stdout)


@contextmanager
def pause():
    """Caller holds the deployment lock. Release project locks before resuming."""
    baseline = owner_action("probe")
    if baseline is None:
        yield
        return
    try:
        owner_action("stop")
        yield
    finally:
        owner_action("resume", baseline)


def retry(state=Path("/var/lib/nixos-updates")):
    try:
        owner_action("probe")
    except Busy as error:
        print(error)
        return
    for marker, unit in (("waiting-for-os", "nixos-os-update.service"),
                         ("waiting-for-headroom", "nixos-flake-update.service")):
        if (state / marker).is_file():
            subprocess.run(["systemctl", "start", "--no-block", unit], check=True)


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "retry":
        retry()
        sys.exit(0)
    from token_eye_update import SERVICE, Updater, command

    updater = Updater()
    if action == "probe":
        try:
            print(json.dumps(probe(updater, command, SERVICE)))
        except Busy:
            sys.exit(75)
    elif action in ("stop", "resume"):
        command("systemctl", "--user", "start" if action == "resume" else "stop", SERVICE, timeout=50)
        if action == "resume":
            updater.wait_ready(json.load(sys.stdin))
        print("null")
    else:
        sys.exit(2)
