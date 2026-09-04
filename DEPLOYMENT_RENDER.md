# Render deployment

## Build command
```text
pip install -r requirements.txt && python -m playwright install chromium
```

## Start command
```text
python main.py
```

## Environment variables
```text
DISCORD_TOKEN=your_new_token
ADMIN_USER_ID=your_discord_user_id
OWNER_GUILD_ID=your_owner_server_id
CHECK_INTERVAL_SECONDS=15
MONITOR_CONCURRENCY=5
SCREENSHOT_ENABLED=true
INSTAGRAM_TIMEOUT_SECONDS=30
```

For a paid Render Persistent Disk mounted at `/var/data`, set:
```text
DATABASE_PATH=/var/data/instawatch.db
```

## Health checks
- `/` = process liveness
- `/health` = JSON service status
- `/ready` = JSON readiness status

## Important Render limitation
SQLite on Render's normal ephemeral filesystem is not durable across restarts/redeploys/spin-downs. For a commercial always-on deployment, use a persistent disk or, preferably, PostgreSQL.

## Rate-limit handling
The monitor does not use login credentials, CAPTCHA solving, proxy rotation, or access-control bypasses. HTTP 429 responses enter exponential per-account cooldown instead of immediately retrying.
