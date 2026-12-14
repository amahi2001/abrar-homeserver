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
