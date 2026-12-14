# External availability

The [external availability workflow](https://github.com/amahi2001/abrar-homeserver/actions/workflows/external-availability.yml)
checks public Nextcloud HTTPS readiness and the public SSH handshake every 15
minutes from a GitHub-hosted runner. It also supports manual dispatch. GitHub
Actions can deliver failures by email or in the web inbox of the schedule actor
when that account has Actions notifications enabled. Select **Only notify for
failed workflows** in [notification settings](https://github.com/settings/notifications)
to avoid routine success messages.

GitHub can delay scheduled runs, and disables schedules in public repositories
after 60 days without repository activity. Check the workflow's recent runs and
re-enable it from the Actions page if needed. Failed runs indicate an application
or public network-path problem. Use the host journal and the individual SSH and
HTTPS step results to distinguish them.

See [GitHub's workflow notification guide](https://docs.github.com/en/subscriptions-and-notifications/how-tos/managing-github-actions-notifications)
and [schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

## Tailscale enrollment

`tailscale-expiry-alert.timer` reads the local node's expiry hourly and sends a
single private Telegram warning at each of 30, 7, and 1 days before expiry, plus
one when reauthorization is required. It uses the existing Hermes bot's private
home chat and sends over ordinary HTTPS so it can report an expired tailnet.
Delivery failures retry on the next check. Inspect them with
`journalctl -u tailscale-expiry-alert.service`. The external GitHub workflow
covers a complete host or internet outage while Telegram is unreachable.

Tailscale administrators can choose **Disable Key Expiry** for the existing
server in the [Machines page](https://login.tailscale.com/admin/machines). That
node then stays enrolled until revoked and its advance-expiry warnings stop.
See [Tailscale key expiry](https://tailscale.com/docs/features/access-control/key-expiry).
