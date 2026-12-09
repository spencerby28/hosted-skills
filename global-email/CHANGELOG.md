# Changelog

## 0.11.0 (2026-12-08)

- Errors are no longer silent: every error is kept in a small log on your machine, and an error the guide does not explain now tells the agent to report it with global-email feedback --last-error

## 0.10.1 (2026-12-08)

- When Gmail or another mail service rejects a request, you now get a short error message in the normal output instead of only a Python crash; reading an iCloud or Yahoo message that is no longer there now says it was not found

## 0.10.0 (2026-12-08)

- New: global-email update installs the newest version in place. It checks the download first, keeps a backup, and puts the old files back if anything fails. Your accounts and passwords are not touched
- Older versions (before 0.10.0) have no update command: update by hand once using 'Updating An Existing Install' in the guide, then use global-email update from then on

## 0.9.0 (2026-12-07)

- Outlook results now say whether each message was sent by you (is_sent) and which folder it is in (folder_id)
- Guide: says what to do when Yahoo shows no app password option

## 0.8.1 (2026-12-07)

- Outlook search now warns when it stops near 250 results instead of silently returning fewer; new --until lets you search in date windows

## 0.8.0 (2026-12-03)

- Outlook calendar: global-email calendar lists events, create-event adds them (with attendees it sends invitations, so confirm first)
- Microsoft accounts signed in before 0.8.0 run setup-microsoft once more to approve calendar access
- Calendar is built on a provider table so Google Calendar can be added next

## 0.7.1 (2026-12-03)

- ZIP launcher finds mail_bridge.py when it is reached through a symlink
- Release notes are joined with semicolons in the update notice

## 0.7.0 (2026-12-03)

- Daily update check: when a newer version is out, every result says so and points to the update steps
- CHANGELOG.md ships in the package
- scripts/release.py: one-command release for maintainers

## 0.6.1 (2026-12-03)

- Shared Google client for friends: Gmail without creating your own Google Cloud project.

## 0.6.0 (2026-12-03)

- `global-email feedback` and anonymous usage records (`global-email telemetry` shows what is sent).

## 0.5.2 (2026-12-03)

- Yahoo Mail (and an iCloud preset), `global-email folders`, drafts folder found automatically, in-place updates.

## 0.5.1 (2026-12-03)

- Default folder is `~/.global-email` (older `~/.codex/global-email` installs keep working).

## 0.5.0 (2026-12-03)

- Microsoft 365 / Outlook.com accounts through Microsoft Graph (`setup-microsoft`).
