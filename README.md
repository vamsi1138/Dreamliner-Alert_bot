# Dreamliner Telegram Alert

Small Python monitor that polls the Dreamliner Projects API and sends Telegram alerts when projects or task counts change. It no longer uses Playwright, Selenium, browser sessions, or dashboard scraping.

## Project Change Alerts

- New projects
- Draft increases

Operational warnings are still sent if the API or authentication fails.

## Setup

1. Create a Telegram bot with `@BotFather` and copy the bot token.
2. Create a private Telegram channel.
3. Add your bot as an admin of the channel with permission to post messages.
4. Send one message in the channel, then open:

   ```text
   https://api.telegram.org/botYOUR_BOT_TOKEN/getUpdates
   ```

   Copy the channel chat id. It usually starts with `-100`.

5. Install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

6. Copy `.env.example` to `.env` and fill in:

   ```text
   TELEGRAM_BOT_TOKEN=YOUR_TELEGRAM_BOT_TOKEN
   TELEGRAM_CHANNEL_ID=YOUR_TELEGRAM_CHANNEL_ID
   DREAMLINER_API_TOKEN=YOUR_DREAMLINER_BEARER_TOKEN
   DREAMLINER_REFRESH_TOKEN=YOUR_DREAMLINER_REFRESH_TOKEN
   ```

7. Start monitoring:

   ```powershell
   python dreamliner_alert.py monitor
   ```

## Configuration

```text
DREAMLINER_API_URL=https://api.dreamliner.scaler.com/v1/projects
DREAMLINER_REFRESH_URL=https://api.dreamliner.scaler.com/v1/auth/refresh
DREAMLINER_REFRESH_TOKEN_FIELD=refresh_token
DREAMLINER_API_PAGE=1
DREAMLINER_API_PAGE_SIZE=8
CHECK_INTERVAL_SECONDS=30
SNAPSHOT_FILE=last_state.json
REQUEST_TIMEOUT_SECONDS=20
CONSECUTIVE_FAILURE_LIMIT=3
EMERGENCY_ALERT_INTERVAL_SECONDS=43200
DEBUG=false
LOG_FILE=dreamliner_alert.log
LOG_MAX_BYTES=1048576
LOG_BACKUP_COUNT=5
```

Access and refresh tokens are loaded only from environment variables. The bot does not hardcode or persist Dreamliner tokens.

If the Projects API returns `401 Unauthorized`, the bot tries to refresh the access token when `DREAMLINER_REFRESH_TOKEN` is set. If refresh succeeds, it retries the Projects API once.

If the refresh endpoint returns `400`, `401`, or `404`, refresh attempts are disabled for the current process and the bot sends:

```text
⚠️ Dreamliner Refresh Failed

Refresh token could not obtain a new access token.

Manual login may be required.
```

If access is invalid, refresh fails, or the API stays inaccessible, the bot enters degraded mode and sends this no more than once every 12 hours:

```text
🚨 Dreamliner Authentication Expired

Monitoring continues in degraded mode.

Please log in to Dreamliner and update credentials.
```

With `DEBUG=true`, the bot logs full Projects API responses and project comparison results. Keep `DEBUG=false` for production.

## Production Behavior

On `monitor` startup, the bot calls the Dreamliner API once and logs the project count. It does not send a startup Telegram alert.

After `CONSECUTIVE_FAILURE_LIMIT` API failures, it sends:

```text
⚠️ Dreamliner API Warning

3 consecutive API failures detected.

Status:
500
```

## Migration From Playwright Version

1. Remove Playwright from your environment:

   ```powershell
   pip uninstall playwright
   ```

2. Install the updated dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

3. Add `DREAMLINER_API_TOKEN` to `.env`. Add `DREAMLINER_REFRESH_TOKEN` too if Dreamliner provides one.

4. You can keep `last_state.json`; the new version still stores project snapshots there. If the file came from the old browser scraper, the first API run creates a clean API baseline so you do not get noisy migration alerts.

5. Stop using the old command:

   ```powershell
   python dreamliner_alert.py login
   ```

   The API version does not need browser login or `storage_state.json`.

## Commands

Run one check and exit:

```powershell
python dreamliner_alert.py check
```

Run continuously every 30 seconds:

```powershell
python dreamliner_alert.py monitor
```

## Logging

The bot logs:

- Dreamliner API response status
- Number of projects detected
- Changes detected
- Telegram response status
- Telegram messages sent
- API errors and automatic retry information
- `401 Unauthorized` warnings
- Token refresh attempts and refresh failures
- Startup authentication test results
- Shutdown time, last successful API poll, and tracked project count

## Deployment Readiness Checklist

Before deployment:

```text
□ DREAMLINER_API_TOKEN configured
□ DREAMLINER_REFRESH_TOKEN configured
□ TELEGRAM_BOT_TOKEN configured
□ TELEGRAM_CHANNEL_ID configured
□ Startup authentication test passes
□ Debug mode disabled
□ Snapshot file created
□ Logs rotating properly
```

## Notes

Please check Dreamliner's Terms of Service before running automated monitoring.
