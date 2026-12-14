import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


def expiry_warning(status, now):
    expiry = (status.get("Self") or {}).get("KeyExpiry")
    expires = datetime.fromisoformat(expiry) if expiry and not expiry.startswith("0001-") else None
    if status.get("BackendState") in {"NeedsLogin", "NeedsMachineAuth"} or (expires and expires <= now):
        return "authorization-required", "BuildFleet needs Tailscale reauthorization."
    if status.get("BackendState") != "Running":
        raise ValueError("Tailscale is not reporting an enrollment state")
    if expires:
        for days in (1, 7, 30):
            if expires - now <= timedelta(days=days):
                date = expires.astimezone().strftime("%b %d, %Y at %I:%M %p %Z")
                return f"{expiry}:{days}", f"BuildFleet's Tailscale key expires on {date}."
    return None


def send(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_HOME_CHANNEL", "")
    allowed = {value.strip() for value in os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",") if value.strip()}
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"[1-9][0-9]*", chat):
        raise ValueError("No valid private Telegram destination")
    if allowed and chat not in allowed:
        raise ValueError("The Telegram home channel is outside the configured allowlist")
    data = urlencode({"chat_id": chat, "text": message}).encode()
    with urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15) as response:
        if not json.load(response).get("ok"):
            raise ValueError("Telegram did not confirm delivery")


def main():
    result = subprocess.run([sys.argv[1], "status", "--json"], capture_output=True, timeout=10)
    warning = expiry_warning(json.loads(result.stdout), datetime.now(timezone.utc))
    receipt = Path(os.environ["STATE_DIRECTORY"]) / "last-warning"
    if not warning:
        receipt.unlink(missing_ok=True)
        print("Tailscale key requires no expiry warning.")
        return
    key, message = warning
    if receipt.exists() and receipt.read_text() == key:
        return
    send(message + " Manage the existing device at https://login.tailscale.com/admin/machines")
    pending = receipt.with_suffix(".pending")
    pending.write_text(key)
    pending.replace(receipt)
    print("Tailscale expiry warning delivered to the configured private Telegram chat.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        # The request URL contains the bot token. Log the error type without its URL.
        sys.exit(f"Tailscale expiry alert failed ({type(error).__name__}); the timer will retry.")
