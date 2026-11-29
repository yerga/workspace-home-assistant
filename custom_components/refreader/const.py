"""Internal DNS names assigned by Supervisor to the two Refreader installations."""

DOMAIN = "refreader"
LOCAL = "Local app"
REPOSITORY = "Workspace GitHub repository"
HOSTS = {LOCAL: "local-refreader-sync", REPOSITORY: "8c912610-refreader-sync"}


def bridge_url(data):
    # Entries created before the repository release belong to the local app.
    return "http://" + HOSTS[data.get("installation", LOCAL)] + ":8731/sync"
