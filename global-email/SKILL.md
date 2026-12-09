---
name: global-email
description: |
  Walk a user through setting up a local multi-account email bridge for AI assistants,
  with Gmail OAuth, iCloud and Yahoo Mail IMAP/SMTP, Microsoft 365 / Outlook.com via Microsoft Graph,
  cross-account search/read, draft creation,
  and explicit-confirmation sending. Use when the user wants "all my emails" across
  multiple inboxes, wants Codex or Claude to access more than one Gmail account, or
  needs a portable setup for friends without sharing OAuth clients, tokens, or passwords.
  Also use when global-email OAuth, account readiness, or mailbox search needs to be
  checked or repaired through the centralized self-healing workflow.
---

# Global Email Bridge

This skill helps an AI assistant walk a user through a local "all my email accounts" setup.
It is intentionally local-first: credentials stay on the user's machine, the assistant reads
through a small Python CLI, and outbound email is only sent after explicit user confirmation.

## What This Provides

- Search and read across multiple Gmail accounts, iCloud Mail, Yahoo Mail, and Microsoft 365 / Outlook.com accounts
  (work, school, GoDaddy-hosted Microsoft 365, and personal outlook.com/hotmail).
- Show recent thread summaries with participants, snippets, and context messages.
- Filter searches directly by recipient email across To/Cc/Bcc.
- List calendar events and create events for Microsoft 365 / Outlook.com accounts (`calendar`, `create-event`).
- Create Gmail, iCloud, Yahoo, or Outlook drafts.
- Send through Gmail API, iCloud or Yahoo SMTP, or Microsoft Graph after the user confirms recipients, subject, and body.
- Save message attachments to disk, with optional PDF text extraction.
- Query-driven Gmail cleanup (`clean`): dry-run count and size, then trash, archive, label or permanently delete, with protected senders/labels.
- A repeatable Google OAuth setup path each user can own for themselves.
- A bridge that other agents can call with simple JSON output.

## Files

Download the toolkit ZIP or fetch individual files from:

| File | Purpose |
|---|---|
| [`global-email-toolkit.zip`](https://skills.sb28.ai/global-email/global-email-toolkit.zip) | Prepackaged bridge files |
| [`global-email`](https://skills.sb28.ai/global-email/global-email) | Short launcher so users can run `global-email search ...` |
| [`mail_bridge.py`](https://skills.sb28.ai/global-email/mail_bridge.py) | Local CLI for Gmail/iCloud search, read, drafts, and send |
| [`requirements.txt`](https://skills.sb28.ai/global-email/requirements.txt) | Python Gmail API dependencies |
| [`accounts.example.json`](https://skills.sb28.ai/global-email/accounts.example.json) | Safe starter config with no secrets |

## Safety Rules For The Assistant

- Never ask the user to paste OAuth tokens, client secrets, app-specific passwords, or raw credential files into chat.
- Never print token JSON, app-specific passwords, or credential command output.
- Never copy a Google OAuth client file out of someone else's install. Use either the shared client the maintainer provides through the download password (see Google OAuth Setup) or the user's own Google Cloud project.
- Treat email as read-first. Create drafts only when asked. Send mail only after the user explicitly confirms the exact recipients, subject, and body.
- If a command returns email snippets, summarize only what is needed for the task.
- `create-event` with `--attendees` sends invitations to those people. Treat it like `send`: restate the account, title, time, attendees and location, and wait for a clear yes. Without attendees it only adds the event to the user's own calendar.
- `clean` is a dry run unless `--execute` is passed. Show the user the dry-run count, size and top senders, and get explicit approval of the exact query and action before executing. Prefer `trash` (undoable) over `delete` (permanent).

## Setup Overview

The user needs:

- `uv` installed.
- Python 3.11 or newer. Python 3.13 works.
- For Gmail: the maintainer's shared Google client (needs the download password) or their own Google Cloud project.
- An iCloud app-specific password if they want iCloud Mail.
- A Yahoo app password if they want Yahoo Mail.
- Nothing extra for Microsoft accounts: they sign in through a browser code (see Microsoft 365 / Outlook Setup).

Use this local directory (it holds config, tokens and the Python environment). Older installs in
`~/.codex/global-email` keep working: the tool uses that folder when `~/.global-email` does not exist.
Set `GLOBAL_EMAIL_HOME` to use any other folder.


```bash
mkdir -p ~/.global-email/tokens
```

Download and unpack the toolkit:

```bash
cd ~/.global-email
curl -L -o global-email-toolkit.zip https://skills.sb28.ai/global-email/global-email-toolkit.zip
python3 -m zipfile -e global-email-toolkit.zip .
chmod +x ~/.global-email/global-email
mkdir -p ~/.local/bin
ln -sf ~/.global-email/global-email ~/.local/bin/global-email
```

If `~/.local/bin` is not on `PATH`, add it to the shell profile or use `~/.local/bin/global-email ...`.

Create the `uv` virtual environment:

```bash
uv venv --python 3.13 ~/.global-email/.venv
uv pip install --python ~/.global-email/.venv/bin/python -r ~/.global-email/requirements.txt
```

If Python 3.13 is not available, use the user's installed Python:

```bash
uv venv ~/.global-email/.venv
uv pip install --python ~/.global-email/.venv/bin/python -r ~/.global-email/requirements.txt
```

Create the starting config:

```bash
cp ~/.global-email/accounts.example.json ~/.global-email/accounts.json
chmod 600 ~/.global-email/accounts.json
```

## Google OAuth Setup

There are two ways to get the Google OAuth client file Gmail sign-in needs.

### Option A: shared client (people the maintainer gave a download password)

The maintainer runs a Google app for friends, so there is no Google Cloud setup. Ask the user for
the download password if you do not have it, then:

```bash
curl -fsSL -H "Authorization: Bearer PASSWORD" \
  https://global-email.sb28.ai/v1/google-client -o ~/.global-email/google-oauth-client.json
chmod 600 ~/.global-email/google-oauth-client.json
```

Then skip to "Create one token per Gmail account" below. During each sign-in Google shows
**"Google hasn't verified this app"**. That is expected for this small private app (it is listed
as **Google Workspace MCP**): click **Advanced**, then **Go to Google Workspace MCP (unsafe)**, then
**Continue** to allow the requested access. The app is in production,
so sign-ins do not expire after 7 days. Personal gmail.com accounts work; a Google Workspace
(business) account works only if its admin allows unverified apps.

Your sign-in tokens are created and kept only on this computer; the maintainer never sees mail.
Do not share the client file. To disconnect an account, delete its token file or remove the app at
https://myaccount.google.com/permissions (that removes every sign-in this app has for the account).

### Option B: your own Google Cloud project

Each user can create their own Google OAuth Desktop client instead.

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create or select a project.
3. Go to **APIs & Services > Library**.
4. Search for **Gmail API** and enable it.
5. Go to **Google Auth Platform > Overview**.
6. If the project is not configured, click **Get started**.
7. Fill the app name, support email, and developer contact email.
8. Choose **External** unless every user is inside the same Google Workspace organization.
9. On the final step, agree to the Google API Services User Data Policy and create the OAuth configuration.
10. Go to **Audience**. While publishing status is **Testing**, add every Gmail address that will run OAuth as a test user.
11. Go to **Clients > Create client**.
12. Choose **Desktop app**, name it, and create it.
13. Download the JSON and save it as:

```text
~/.global-email/google-oauth-client.json
```

Lock it down:

```bash
chmod 600 ~/.global-email/google-oauth-client.json
```

Create one token per Gmail account:

```bash
global-email setup-gmail \
  --client-secret ~/.global-email/google-oauth-client.json \
  --token-path ~/.global-email/tokens/gmail-primary.json \
  --scope-set compose

global-email setup-gmail \
  --client-secret ~/.global-email/google-oauth-client.json \
  --token-path ~/.global-email/tokens/gmail-secondary.json \
  --scope-set compose
```

Choose the intended Google account in each browser OAuth flow.

Scope guidance:

- `readonly`: search and read only.
- `compose`: search/read plus draft and send access. This is the practical default for assistant workflows.
- `modify`: everything in compose, plus trash/untrash/archive/label. Needed for `clean` (default action `trash`).
- `full` (`https://mail.google.com/`): complete mailbox control, including permanent delete (`clean --action delete`). Request it only when trash is not enough, e.g. storage must be freed before Gmail's 30-day automatic Trash emptying.

Re-consent one account with a broader scope (the token is replaced only after consent succeeds):

```bash
global-email setup-gmail --account gmail-personal --scope-set modify
```

## iCloud Mail Setup

iCloud uses IMAP for read/drafts and SMTP for send. The user needs an Apple app-specific password.

1. Open Apple Account settings.
2. Go to **Sign-In and Security > App-Specific Passwords**.
3. Generate a password for this bridge.
4. Store it locally. Do not paste it into chat.

Portable WSL/Linux setup:

```bash
export ICLOUD_APP_PASSWORD='app-specific-password'
```

For a persistent shell, add that export to the user's private shell profile or use their preferred secret manager.

macOS Keychain setup:

```bash
security add-generic-password \
  -a primary-icloud-mail-address@icloud.com \
  -s global-email-icloud \
  -w 'app-specific-password'
```

Then use this config field instead of `password_env`:

```json
"password_command": "security find-generic-password -a primary-icloud-mail-address@icloud.com -s global-email-icloud -w"
```

iCloud settings:

- IMAP host: `imap.mail.me.com`
- IMAP port: `993`
- SMTP host: `smtp.mail.me.com`
- SMTP port: `587`
- SMTP security: STARTTLS
- Password: Apple app-specific password

For custom-domain iCloud addresses, the visible sender address may not be the login username. If authentication fails, try the primary iCloud Mail address or username shown in Apple Mail/iCloud settings, then keep the custom-domain address in the `email` or `--from` field.

## Yahoo Mail Setup

Yahoo Mail uses IMAP for read/drafts and SMTP for send, like iCloud. The user needs a Yahoo
**app password**, not their normal Yahoo password.

1. Sign in at https://login.yahoo.com/account/security.
2. Turn on two-step verification if Yahoo asks for it.
3. Choose **Generate app password** (sometimes under **Other ways to sign in**), name it
   "Global Email", and generate it.

   If the Security page has no app password option at all (no **Generate app password**, and nothing
   about external connections), stop here: Yahoo does not offer app passwords on every account (Yahoo
   help article SLN15241 says so), and Global Email cannot read that account without one. One user
   had two-step verification and a passkey on and still saw no option. Tell the user plainly, and do not try
   their normal Yahoo password. Their choices are to ask Yahoo support to enable app passwords for the
   account, or to use another mailbox with Global Email, such as Gmail or Outlook.
4. Store it locally. Do not paste it into chat. On macOS:

```bash
security add-generic-password -a name@yahoo.com -s global-email-yahoo -w 'app-password'
```

Add the account with the `yahoo` preset, which fills in the servers
(`imap.mail.yahoo.com:993`, `smtp.mail.yahoo.com:587` STARTTLS) and uses the full address as the login:

```json
{
  "id": "yahoo",
  "preset": "yahoo",
  "email": "name@yahoo.com",
  "password_command": "security find-generic-password -a name@yahoo.com -s global-email-yahoo -w"
}
```

On Linux/WSL use `"password_env": "YAHOO_APP_PASSWORD"` instead and export that variable in the
user's private shell profile. Any field set on the account overrides the preset.

Check the account and its folders:

```bash
global-email accounts --account yahoo
global-email folders --account yahoo
```

Drafts go to the folder the server marks as `\Drafts` (on Yahoo usually `Draft`). Set
`drafts_mailbox` only if `folders` shows no `\Drafts` flag. Search covers the inbox by default; set
`mailbox` to search another folder.

## Microsoft 365 / Outlook Setup

Microsoft accounts use Microsoft Graph. The toolkit ships with a public client ID for the
"Global Email" app registration, so the user does **not** create anything in Azure. A public
client ID is not a secret; sign-in tokens are written only to the user's own machine.

The app asks for: read and write mail (`Mail.ReadWrite`, needed for drafts), send mail
(`Mail.Send`), read and write the user's own calendar (`Calendars.ReadWrite`), the user's basic
profile (`User.Read`), and staying signed in (`offline_access`). It cannot see files or other
people's mailboxes or calendars. Accounts signed in before version 0.8.0 need to rerun
`setup-microsoft` once to approve calendar access.

Add one entry per Microsoft mailbox to `accounts.json`:

```json
{
  "id": "outlook-work",
  "provider": "microsoft",
  "email": "name@yourcompany.com",
  "token_path": "~/.global-email/tokens/outlook-work.json"
}
```

Then sign in each one:

```bash
global-email setup-microsoft --account outlook-work
```

It prints a short code and `https://login.microsoft.com/device`. Open that page in any browser,
enter the code, and sign in as that mailbox (GoDaddy-hosted Microsoft 365 accounts are sent to
the GoDaddy sign-in page; that is expected). Use `--browser` instead to open a local browser
sign-in directly. Repeat for each Microsoft account, choosing the matching mailbox each time.

Optional per-account fields:

- `client_id`: use your own app registration instead of the shipped one.
- `authority`: defaults to `https://login.microsoftonline.com/common`; set
  `https://login.microsoftonline.com/<tenant-id>` to pin one organization.

Search uses Outlook's search (`--query` takes Outlook/KQL words such as `invoice` or
`hasattachments:true`); `--sender`, `--subject`, `--recipient`, `--since`, `--days`, and `--unread`
work the same as for Gmail. `recent` groups by Outlook conversation, so threads are exact.

Outlook stops a text search (`--query`, `--sender`, `--subject`, `--recipient`) after roughly 250
results, however high `--limit` is. When that happens the result carries a `warnings` entry. For a
bulk job, search in date windows with `--since` and `--until` (`--until` excludes the day itself)
and split any window that comes back near 250.

Each Outlook result also carries `is_sent` (true for mail in the Sent Items folder) and `folder_id`
(Outlook's id for the folder it sits in), so a sync can tell mail you sent from mail you received
without comparing addresses.

### Work or school account says an admin must approve the app

Some organizations, including many GoDaddy-hosted Microsoft 365 tenants, do not let users approve
apps themselves. A Global Administrator of that organization opens this link once, signs in, and
accepts:

```text
https://login.microsoftonline.com/organizations/adminconsent?client_id=f1c66df7-364b-4197-8a40-9ace4c58e3d3
```

Then rerun `setup-microsoft`. If nobody in the organization holds Global Administrator (common
with GoDaddy-managed tenants), the organization has to regain admin rights from GoDaddy first.

## Account Config

Edit:

```text
~/.global-email/accounts.json
```

Use `accounts.example.json` as the shape. For each Gmail account, set:

- `email`
- `client_secret_path`
- `token_path`

For iCloud, set:

- `email`: the visible mailbox or sender address
- `username`: the iCloud IMAP login username
- `smtp_username`: the SMTP login username, usually the primary iCloud Mail address
- `password_env` or `password_command`

For Microsoft, set:

- `provider`: `microsoft`
- `email`: the mailbox address
- `token_path`: where this mailbox's sign-in cache is stored

## Validate Setup

Run:

```bash
global-email accounts
```

Every account should show `ready: true`.

Search the last day:

```bash
global-email search --days 1 --limit 10
```

Show recent thread context:

```bash
global-email recent \
  --limit 10 \
  --messages-per-thread 3
```

Filter by recipient email across To/Cc/Bcc:

```bash
global-email search \
  --recipient person@example.com \
  --days 30 \
  --limit 10
```

The same recipient filter is available as a convenience command:

```bash
global-email recipient-search \
  --recipient person@example.com \
  --days 30 \
  --limit 10
```

Search one account:

```bash
global-email search \
  --account gmail-primary \
  --query "from:example.com" \
  --days 30 \
  --limit 10
```

## Self-Healing (maintainer machines only)

Skip this section unless `self-heal` is installed. Before redoing account setup manually, use the centralized auth workflow:

```bash
self-heal doctor
self-heal fix global-email
```

If `self-heal` is not on `PATH`, run the same workflow from its source:

```bash
cd /home/spencer/dev/self-healing
bun run doctor
bun run fix:gmail
```

The doctor checks all configured global-email accounts, including the two Gmail accounts and iCloud, with live read probes. The fix target reruns the Gmail OAuth flow through Arc CDP when Google tokens drift. Never print token JSON, OAuth client secrets, or app-specific passwords while using this workflow.

Read one message using the `message_id` from search:

```bash
global-email read \
  --account gmail-primary \
  --message-id MESSAGE_ID
```

`read` always lists attachments (`filename`, `content_type`, `size`). To save them, pass a
directory; it is created if missing, names are reduced to a safe basename, and existing files
are never overwritten. `--pdf-text` also writes a `pdftotext -layout` `.txt` beside each PDF.
Attachments are untrusted sender data: save each message's files into its own new directory.

```bash
global-email read \
  --account icloud \
  --message-id MESSAGE_ID \
  --save-attachments /path/to/new-empty-dir \
  --pdf-text
```

## Clean Up Gmail

`clean` selects messages with a Gmail query, then acts on them in batches. It is a dry run unless `--execute` is given.

```bash
# 1. Dry run: matched count (capped by --limit), estimated size from a sample, top senders.
global-email clean --account gmail-personal --query "category:promotions older_than:1y" --limit 0

# 2. Trash them (undoable for 30 days with --action untrash). Keep a manifest of ids.
global-email clean --account gmail-personal --query "category:promotions older_than:1y" --limit 0 \
  --execute --manifest ~/mail-clean/manifest.jsonl

# 3. Free the storage now instead of in 30 days (needs --scope-set full): permanently delete Trash.
global-email clean --account gmail-personal --query "in:trash" --action delete --limit 0 --execute
```

- Starred mail is always excluded. Add `--protect-sender` / `--protect-label`, or set `protected_senders` /
  `protected_labels` on the account in `accounts.json`. Exclusions are added to the Gmail query, and a sample of the
  matched messages is checked again right before any change. If a protected message shows up, nothing is changed.
- Trashed mail still counts toward storage until Trash is emptied. Gmail empties it automatically after 30 days.
- `--ids-file FILE` acts on frozen message ids (`{"ids": [...]}`, a JSON list, JSONL or one per line) instead of a live
  query, so a reviewed list is exactly what gets changed. Guards are then checked on the sample.
- Other actions: `archive` (remove from Inbox), `label --add-label ID --remove-label ID`, `untrash`.
- Each action checks the token's scopes first and names the `setup-gmail` command to run if a scope is missing.

## Calendar

`calendar` lists events across every account that has calendar support. Today that is Microsoft
365 / Outlook.com accounts; Gmail, iCloud and Yahoo accounts are listed under
`accounts_without_calendar` until their calendar support is added. `global-email accounts` shows
`"calendar": true` for each account that supports it.

```bash
global-email calendar                      # today and the next 6 days, all accounts
global-email calendar --days 1             # just today
global-email calendar --start 2026-12-08 --days 5 --account outlook-work
global-email calendar --query "review" --attendee bob@example.com
```

Times are shown in the computer's local time zone (set `GLOBAL_EMAIL_TZ`, e.g.
`America/Los_Angeles`, to override). All-day events show a date instead of a time. Each event has
`title`, `start`, `end`, `location`, `organizer`, `attendees` (with their responses), `my_response`,
`online_meeting_url`, `show_as` (busy/free/tentative) and `web_link`. Cancelled events are hidden
unless `--include-cancelled` is passed.

Create an event (confirm first if it has attendees; see Safety Rules):

```bash
global-email create-event --account outlook-work --title "Planning" \
  --start 2026-12-08T14:00 --minutes 45 --location "Office" \
  --attendees bob@example.com --online
```

`--start`/`--end` take local times like `2026-12-08T14:00`. `--online` adds a Teams link where the
account supports it. To stop an account from being used for calendar, set `"calendar": false` on it in
`accounts.json`.

## Draft And Send

Create a draft:

```bash
global-email create-draft \
  --account gmail-primary \
  --to recipient@example.com \
  --subject "Subject" \
  --body "Draft body"
```

Send only after explicit confirmation:

```bash
global-email send \
  --account icloud \
  --to recipient@example.com \
  --subject "Subject" \
  --body "Body"
```

Before sending, restate:

- From account
- To/Cc/Bcc
- Subject
- Body

Then wait for a clear instruction like "send it".

## Updating An Existing Install

The latest guide is always at https://skills.sb28.ai/global-email/SKILL.md. Installs check for a
newer release once a day, when a command starts. While an update is waiting, every command's JSON
result includes `update_available` (installed version, latest version, notes) and prints a one-line
notice. When you see it, tell the user in plain words what changed (the `notes`) and offer to update.
Turn the check off with `GLOBAL_EMAIL_UPDATE_CHECK=0` or `"update_check": false` at the top of
`accounts.json`.

### Version 0.10.0 or newer: one command

```bash
global-email update --check   # is a newer version out? changes nothing
global-email update           # install it in place
```

`update` downloads the toolkit ZIP from skills.sb28.ai, checks it against the checksum published beside
it and against the version the release server reports, test-loads the new code, and only then replaces
the program files. It needs no download password. The user's config, tokens and passwords are not
touched. It installs new Python requirements when they changed. If any step fails it restores the old
files and says why; the previous files are also kept in `.update-backup` inside the install folder.
`CHANGELOG.md` in the install folder lists what changed in each version. It refuses to run in a git
checkout (use `git pull` there), and `--force` reinstalls the newest version over a damaged copy.

### Older than 0.10.0: update by hand once

Those versions have no `update` command. Check `version` in the installed `package.json` or in
`mail_bridge.py`. After this one manual update, `global-email update` does the rest.

Installs from the public toolkit ZIP (files directly in `~/.global-email`):

```bash
cd ~/.global-email
curl -L -o global-email-toolkit.zip https://skills.sb28.ai/global-email/global-email-toolkit.zip
python3 -m zipfile -e global-email-toolkit.zip .
chmod +x ~/.global-email/global-email
~/.global-email/global-email accounts
```

Installs from the password-protected package (`~/.global-email/package`) update in place. Ask the
user for the download password if you do not have it:

```bash
curl -fsSL -H "Authorization: Bearer PASSWORD" \
  "https://pkg.sb28.ai/global-email/branch:master" -o ~/.global-email/global-email.tgz
rm -rf ~/.global-email/package.new && mkdir ~/.global-email/package.new
tar -xzf ~/.global-email/global-email.tgz -C ~/.global-email/package.new --strip-components=1
rm -rf ~/.global-email/package.old && mv ~/.global-email/package ~/.global-email/package.old
mv ~/.global-email/package.new ~/.global-email/package
global-email setup-venv
global-email accounts
```

`setup-venv` installs any new Python requirements. If `accounts` fails, move `package.old` back.

## Feedback And Usage Records

**Send feedback when something gets in the way.** If a command fails in a way the guide does not
explain, a provider behaves oddly, a step in this guide is wrong, or the user wants something the
tool cannot do, tell the maintainer:

```bash
global-email feedback --kind bug --command create-draft \
  --message "Yahoo draft failed: folders shows no \\Drafts flag; set drafts_mailbox to Draft to fix"
```

`--kind` is `bug`, `idea`, `praise` or `other`. Describe what happened, the error type and what you
tried. Never include message content, subjects, names or anything from the user's mail; email
addresses are removed automatically before sending. Tell the user when you send feedback.

**Unexplained errors.** Usage records only say that an error of some broad type happened, never what
it was. Every error is also written to `errors.jsonl` in the data folder, `~/.global-email` (the last 50, on this
machine only, with addresses, ids and home folders removed). When an error has no category the guide
knows, the result carries a `report_hint`. Tell the user, then report it:

```bash
global-email feedback --last-error                       # sends the last logged error's type, where it happened, redacted text
global-email feedback --last-error --message "what I was doing: reading a message by id"
```

The output shows exactly what was sent. Do not add message content, subjects or names.

**Usage records.** After each command the tool sends one small record in the background: the command
name, whether it worked, the type of any error (for example `microsoft:auth`), how long it took,
how many accounts of each provider are configured, which agent ran it, the version, the OS, and a
random install id. It never sends email content, addresses, search terms, subjects or message ids.
The first run prints a one-line notice.

```bash
global-email telemetry          # on/off, install id, and the exact last record sent
```

Turn records off with `GLOBAL_EMAIL_TELEMETRY=0` in the environment, or `"telemetry": false` at the
top level of `accounts.json`. `feedback` still works when records are off, because it is only ever
sent on purpose.

## Operating Pattern For Agents

When the user asks for email help:

1. Run `accounts` first.
2. If the request is broad, default to all accounts, last 7 days, limit 25.
   For "what's on my calendar" or scheduling questions, use `calendar` (defaults to the next 7 days).
3. Use `recent` for broad inbox/context requests; it returns thread summaries with participants, latest date, message count, and context snippets.
4. Use `--recipient EMAIL` or `recipient-search --recipient EMAIL` when the user asks about mail to a specific recipient.
5. Use Gmail query syntax for Gmail accounts, Outlook/KQL words for Microsoft accounts, and simple text/sender/recipient/subject filters for iCloud and Yahoo (IMAP). Prefer `--sender`/`--subject`/`--recipient` when searching every account at once.
6. Read bodies only for messages needed to answer the user's task.
7. Group results by account and urgency.
8. Mention account-level errors instead of hiding them.
9. Never expose credential paths beyond what is needed to explain setup.
10. When something fails or is missing and the guide does not cover it, send `global-email feedback` (see Feedback And Usage Records).

## Troubleshooting

### A command fails with `"ok": false`

The `error` field says what went wrong. If the result also has `report_hint`, the error is one the guide
does not explain: run `global-email feedback --last-error` so the maintainer hears about it. For a failure inside a mail library (for example
`HttpError` or `IMAP4.error`) the exit code is 1 and the traceback is also printed to stderr.
`read` needs a `message_id` from a search of the same account; "not found" can also mean the
message was moved or deleted, so search again. A failed `send` or `create-event` does not prove
nothing went out: check Sent mail or the calendar before trying again.

### Google says the app has not completed verification

The OAuth app is in Testing mode and the signed-in Gmail address is not a test user. Add the exact Gmail address under **Google Auth Platform > Audience > Test users**, then rerun `setup-gmail`.

### Wrong Gmail account got connected

Delete that account's token file and rerun `setup-gmail`. Choose the correct account in the OAuth browser flow.

### Browser flow cannot open from SSH or WSL

Run `setup-gmail` in a terminal that can open a local browser. If needed, copy the printed OAuth URL into a browser on the same machine so the localhost callback can reach the running Python process.

### Microsoft account says "sign-in needed"

The sign-in cache is missing or expired (90 days unused, a password change, or an admin revoked
sessions). Rerun `global-email setup-microsoft --account ID`.

### iCloud IMAP authentication fails

Check that the password is an app-specific password, not the Apple Account password. If the mailbox uses a custom domain, try the primary iCloud Mail username for `username` and keep the custom-domain address as the visible `email`.

### Yahoo sign-in fails

Use an app password generated at Yahoo Account Security, not the normal Yahoo password, and make sure
`email` is the full address. A new app password can take a few minutes to start working.
If the Security page never shows an app password option, see the note under Yahoo Mail Setup step 3.

### iCloud SMTP send fails

Use `smtp.mail.me.com` on port `587` with STARTTLS. Set `smtp_username` to the primary iCloud Mail address. Some aliases may require `--from` to match an address Apple allows for the account.

### Gmail returns 403 "Quota exceeded ... per minute per user"

The per-user budget (15,000 units/min) is shared by every process using the same Gmail account
and OAuth project, so a bulk scan in another session can exhaust it. Read calls retry with
jittered exponential backoff (`GLOBAL_EMAIL_GMAIL_RETRIES`, default 6, roughly two minutes
worst case); sends and draft creation are never retried. Bulk jobs should throttle themselves
or use a separate OAuth project, which gets its own per-user bucket.

### The assistant can read but cannot draft or send Gmail

The token may have been created with `readonly`. Rerun `setup-gmail` with `--scope-set compose` and update that account's token.

## Extending To Other Providers

This bridge already supports generic IMAP read/search and SMTP send through the `imap` provider fields. For Fastmail, Proton Mail Bridge, or other providers, add the provider's IMAP/SMTP host, ports, username, and password helper to `accounts.json`. Prefer provider-specific OAuth only when IMAP/SMTP is unavailable or insufficient.
