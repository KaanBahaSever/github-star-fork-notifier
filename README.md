# GitHub Star & Fork Email Notifier ⭐🍴

Zero-dependency GitHub Actions bot that monitors **all public non-fork repositories** (including newly created ones automatically) and sends a clean HTML + plain-text email via Gmail SMTP whenever someone **stars** or **forks** a repo.

## Features

- Automatically discovers all public non-fork repositories owned by the account (no manual webhook per repo).
- Runs every 15 minutes via GitHub Actions (free & unlimited on public repos — zero impact on private Actions quota).
- Zero external packages (`python3` standard library only).
- Safe retry semantics: `state.json` only advances after SMTP delivery succeeds.
- Automatic 30-day heartbeat so GitHub never disables the scheduled workflow due to inactivity.

## Required Secrets (`Settings → Secrets and variables → Actions`)

| Secret | Required | Description |
|---|---|---|
| `GMAIL_USER` | Yes | Your Gmail address (e.g. `you@gmail.com`) |
| `GMAIL_APP_PASSWORD` | Yes | 16-character [Google App Password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification) |
| `NOTIFY_EMAIL` | No | Destination email (defaults to `GMAIL_USER`) |

## Manual Test

Go to **Actions → Star & Fork Email Notifier → Run workflow** and keep **Test e-postası gönder** checked.
