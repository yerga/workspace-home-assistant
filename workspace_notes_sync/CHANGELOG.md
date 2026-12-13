# Releases

## 0.9.9

- Carry optional portable file links between desktops without uploading the files or their local folder paths.
- Synchronize saved task filters, linked page IDs, project connections, and portable layouts with updated desktops. Existing clients preserve the additional data during edits.
- Follow a linked task from a note and open the linked page from its task sheet. Embedded task lists show matching tasks in the web reader.

## 0.9.8

- Refresh Today when the date changes and check for desktop updates when returning to Workspace.
- Check only library revisions while the app is visible. Open editors and unconfirmed saves stay in place.

## 0.9.7

- Open Workspace on Today in Tasks. Notes remain available from the navigation.
- Preserve embedded task and page views when editing a synchronized note.

## 0.9.6

- Synchronize note content containing links to Workspace tasks and notes. Follow note links directly in the web reader.

## 0.9.5

- Synchronize task duration estimates and scheduled focus blocks between Workspace computers.
- Set or clear a duration estimate when editing tasks in Home Assistant.

## 0.9.4

- Return an authentication error for malformed bridge credentials.

## 0.9.3

- Accept and edit Workspace task schedules that repeat every several months or years.
- Update overdue task colors when their scheduled time passes.

## 0.9.2

- Show the Workspace icon and wordmark in the Home Assistant app screens.
- Use the native sidebar icon that matches the Workspace pane layout.

## 0.9.1

- Adds an optional one-time import from a standalone Workspace SQLite backup when moving from a local installation. The app reads only its own configuration folder and refuses to replace an existing library.
- Existing repository installations can update through Home Assistant. The import option is off by default.
- Compatible with bridge version 0.3.0.

## 0.9.0

- Open Notes or Tasks without downloading the other library first.
- Download the rich editor when a note is edited. Retry an interrupted editor download without losing the draft title.
- Keep the task list in place when opening task details. Use the compact header to reach note content sooner on phones.
- Compatible with the existing 0.3.0 Workspace bridge.
