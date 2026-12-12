# Install Refreader library sync

Add the [Workspace repository](https://github.com/yerga/workspace-home-assistant) under **Settings → Apps → Install app → ⋮ → Repositories**, then select **Refreader library sync** from the Workspace section. The repository address is `https://github.com/yerga/workspace-home-assistant`. Home Assistant offers **Update** on this app when a newer version is published. Use **Check for updates** in the app store to refresh the catalog.

For a new installation, configure a private bridge token of 32–128 letters, digits, hyphens or underscores and start the app. Install the repository's [Refreader Core integration](../custom_components/refreader) in your Home Assistant configuration under `custom_components/refreader/`, restart Core and add **Refreader library sync** in **Settings → Devices & services**. Select **Workspace GitHub repository** and enter the same token. Pair your desktops with the same Home Assistant account. The Core integration has a separate release cycle.

## Inspect stored files

Choose **Open Web UI** on the running app. **Show in sidebar** adds a shortcut. **Stored files** shows the physical change database and any active SQLite sidecar files, their sizes and modification times. The database size covers all accounts. Select **changes.sqlite3** to inspect your account’s sync journal. Select a sequence to see its stored event. The service stores a change journal on the server and each desktop builds its own library database from it.

**PDF storage** lists the physical files in your account’s directory, including files uploaded before their reference arrived. Use **Search PDF titles** to match words or parts of words anywhere in a title. Search ignores case and checks the full inventory. Select a completed PDF to open it. Its stored filename is its SHA-256 digest. A filename ending in `.part` is a resumable upload. A journal entry showing **Missing on disk** refers to a PDF that the server cannot find. The viewer only reads data and lists 50 files or events per page. Refresh the page to see new uploads.

## Switch an existing local installation

The local and repository apps have different Supervisor identities, hostnames and private storage. Installing the repository package alone creates a separate library. Follow these steps to preserve the server ID, cursors, all users’ changes, PDFs and incomplete uploads.

1. Finish pending desktop syncs, pause automatic sync on all devices, and stop the **local** Refreader app. Take and download a cold backup that includes that app. Use a decrypted download from Home Assistant. Keep the local installation and this backup for rollback.
2. Install **Refreader library sync** from the Workspace repository and leave it stopped. Before its first start, copy the downloaded backup into `addon_configs/8c912610_refreader_sync/refreader-local-backup.tar` using the Samba share or your usual HAOS file access. Prefer a Refreader-only backup because a full backup may contain unrelated private data.
3. Configure the same bridge token on the repository app and turn on **import_local_backup**. Start the app. The importer checks the database, referenced files and PDF hashes before publishing the restored library. A failed import leaves the destination available for a retry. The importer refuses to overwrite an existing library. After success turn the import option off, remove the transfer archive from the app configuration directory, and retain the original backup separately.
4. Install or update the Core integration from this repository and restart Core. Under **Settings → Devices & services → Refreader → Reconfigure**, select **Workspace GitHub repository**. A blank token keeps your current one. Existing integrations keep using the local app until you switch them.
5. Open the repository app’s **Open Web UI** using the same Home Assistant account. Verify the server ID, journal entries and a known PDF. Sync one desktop, then enable the others. Include the repository app in future Home Assistant backups.

If verification fails before new writes, stop the repository app, start the local one and reconfigure the bridge to **Local app**. If new changes have already been written, back up the repository installation before reconciling differences.


## Trash

Use current Refreader builds on paired desktops with sync app **0.3.3** or later. Moving a paper to Trash keeps it recoverable. Emptying Trash removes the record from the active sync store on successful sync, retains a minimal deletion marker, and removes files only when no current library reference or Saved item uses them. Existing Home Assistant backup archives keep the data they originally captured.

## Research data

Version 0.4.0 adds a separate sync feed for supplementary PDFs, figure clips, notebook entries and publication alerts. Update the sync app and each desktop to share these records. Updated desktops keep research changes queued while connected to an older server. Include this app in Home Assistant backups. The backup importer checks files referenced by both feeds.
