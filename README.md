# Workspace and Refreader for Home Assistant

This repository distributes the Workspace Notes Sync app for Home Assistant OS. Use the app to browse and edit notes and tasks through the Home Assistant sidebar and to synchronize Workspace computers through your Home Assistant account.

**Refreader library sync** synchronizes references and PDFs, includes them in Home Assistant backups, and provides a read-only file and sync journal viewer. For installation, updates and moving an existing local library, see the [Refreader setup guide](refreader_sync/DOCS.md).

## Install and update

In **Settings → Apps → App store**, open the **Repositories** menu and add `https://github.com/yerga/workspace-home-assistant`. Install **Workspace Notes Sync**, set its private bridge token, and start the app. Home Assistant builds the app on your machine. For later releases, open the installed app and choose **Update**. Create a backup before updating.

If you already use a manually installed copy, leave the new app stopped. Back up the local copy. Version 0.9.1 can import a standalone SQLite backup named `workspace-migration.sqlite3` from its own configuration folder on first start. Enable `import_existing_database` before starting, and verify the imported library before switching your computers to the repository installation. The two installations have separate data directories. Desktop sync also requires the matching Workspace bridge integration in Home Assistant Core. Update the bridge separately when a release calls for it.

[Release notes](workspace_notes_sync/CHANGELOG.md)
