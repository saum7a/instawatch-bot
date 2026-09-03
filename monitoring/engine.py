import asyncio
import logging
import os
import re
from datetime import datetime, timezone

import discord
from playwright.async_api import async_playwright

from monitoring.classifier import Status
from screenshots.capture import capture_public_profile


log = logging.getLogger("instawatch.monitor")


def utcnow_dt():
    return datetime.now(timezone.utc)


def parse_iso(value):
    if not value:
        return None

    try:
        # Support both "+00:00" and trailing "Z".
        normalized = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)

        # Make naive timestamps UTC so subtraction never fails.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt
    except Exception:
        return None


def format_datetime(value):
    if not value:
        return "Unknown"

    try:
        dt = datetime.fromisoformat(value)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return str(value)


def format_duration(seconds):
    if seconds is None:
        return "Unknown"

    seconds = max(0, int(seconds))

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return (
        f"{hours} hours, "
        f"{minutes} minutes, "
        f"{seconds} seconds"
    )


def extract_profile_stats(text):
    """Extract public follower/following counts from rendered Instagram text.

    Instagram may render the number and label on separate lines or with
    localized whitespace, so do not require a single literal space.
    """
    text = text or ""

    followers = None
    following = None

    # Examples handled:
    # "13,010 followers", "13.0K followers", "13.0K\nfollowers",
    # "0 followers", etc.
    follower_match = re.search(
        r"(?<![\w.])([0-9][0-9,.]*\s*[KMB]?)\s*followers\b",
        text,
        flags=re.IGNORECASE,
    )
    following_match = re.search(
        r"(?<![\w.])([0-9][0-9,.]*\s*[KMB]?)\s*following\b",
        text,
        flags=re.IGNORECASE,
    )

    if follower_match:
        followers = re.sub(r"\s+", "", follower_match.group(1))
    if following_match:
        following = re.sub(r"\s+", "", following_match.group(1))

    return followers or "Unknown", following or "Unknown"


class BrowserResult:

    def __init__(
        self,
        status,
        confidence,
        reason,
        title="",
        text="",
    ):
        self.status = status
        self.confidence = confidence
        self.reason = reason
        self.title = title
        self.text = text


class MonitoringEngine:

    def __init__(
        self,
        db,
        bot,
        interval_seconds=15,
        screenshot_enabled=True,
        timeout_seconds=30,
    ):

        self.db = db
        self.bot = bot

        self.interval = max(
            15,
            interval_seconds,
        )

        self.screenshot_enabled = screenshot_enabled
        self.timeout_seconds = timeout_seconds

        self.task = None
        self.retry_task = None
        self.running = False

        self.playwright = None
        self.browser = None
        self.browser_context = None
        self.browser_lock = asyncio.Lock()

        # Maximum number of simultaneous Instagram checks.
        self.browser_sem = asyncio.Semaphore(5)

        # account_id -> {
        #     "status": Status,
        #     "count": int
        # }
        self.confirmations = {}

        self.confirmation_required = 3

    # =====================================================
    # START
    # =====================================================

    async def start(self):

        log.info("Starting Playwright browser...")

        self.playwright = await async_playwright().start()

        await self.ensure_browser()
        await self.ensure_pending_table()

        self.running = True

        self.task = asyncio.create_task(
            self.loop()
        )

        log.info(
            "Monitoring engine started: "
            "interval=%ss confirmations=%s",
            self.interval,
            self.confirmation_required,
        )

    # =====================================================
    # STOP
    # =====================================================

    async def stop(self):

        self.running = False

        if self.task:

            self.task.cancel()

            try:
                await self.task
            except asyncio.CancelledError:
                pass

            self.task = None

        if self.retry_task:

            self.retry_task.cancel()

            try:
                await self.retry_task
            except asyncio.CancelledError:
                pass

            self.retry_task = None

        if self.browser:

            try:
                await self.browser.close()
            except Exception:
                pass

            self.browser = None

        if self.playwright:

            try:
                await self.playwright.stop()
            except Exception:
                pass

            self.playwright = None

        log.info("Monitoring engine stopped.")

    # =====================================================
    # BROWSER / PENDING ALERT HELPERS
    # =====================================================

    async def ensure_browser(self):
        """Create/recreate one shared Chromium browser context."""
        async with self.browser_lock:
            browser_ok = False
            if self.browser:
                try:
                    browser_ok = self.browser.is_connected()
                except Exception:
                    browser_ok = False

            if not browser_ok:
                if self.browser:
                    try:
                        await self.browser.close()
                    except Exception:
                        pass

                if not self.playwright:
                    self.playwright = await async_playwright().start()

                try:
                    self.browser = await self.playwright.chromium.launch(
                        headless=True,
                        args=[
                            "--disable-dev-shm-usage",
                            "--no-sandbox",
                        ],
                    )
                    self.browser_context = await self.browser.new_context(
                        viewport={"width": 1280, "height": 900},
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/151.0 Safari/537.36"
                        ),
                        locale="en-US",
                    )

                    # Profile status does not require images, fonts, video, or
                    # other large media. Blocking these makes checks lighter.
                    async def block_heavy_resources(route):
                        if route.request.resource_type in {
                            "image", "media", "font"
                        }:
                            await route.abort()
                        else:
                            await route.continue_()

                    await self.browser_context.route(
                        "**/*",
                        block_heavy_resources,
                    )

                    log.info(
                        "Playwright Chromium is ready (shared context)."
                    )
                    return True

                except Exception:
                    log.exception(
                        "Unable to start Chromium. "
                        "Run: python -m playwright install chromium"
                    )
                    self.browser = None
                    self.browser_context = None
                    return False

            # Browser is connected but context disappeared.
            if self.browser_context is None:
                try:
                    self.browser_context = await self.browser.new_context(
                        viewport={"width": 1280, "height": 900},
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/151.0 Safari/537.36"
                        ),
                        locale="en-US",
                    )
                except Exception:
                    log.exception("Unable to recreate browser context.")
                    return False

            return True

    async def ensure_pending_table(self):
        """Create durable notification queue used when Discord is unavailable."""
        await self.db.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_notifications (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                alert_type TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                duration INTEGER,
                price_usd REAL NOT NULL,
                confidence TEXT NOT NULL,
                reason TEXT NOT NULL,
                screenshot TEXT,
                followers TEXT,
                following TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        # Migrate older installations that do not have the profile-stat columns.
        cursor = await self.db.conn.execute(
            "PRAGMA table_info(pending_notifications)"
        )
        columns = {row["name"] for row in await cursor.fetchall()}

        if "followers" not in columns:
            await self.db.conn.execute(
                "ALTER TABLE pending_notifications ADD COLUMN followers TEXT"
            )
        if "following" not in columns:
            await self.db.conn.execute(
                "ALTER TABLE pending_notifications ADD COLUMN following TEXT"
            )

        await self.db.conn.commit()

    async def queue_notification(
        self,
        account,
        alert_type,
        detected_at,
        duration=None,
        screenshot=None,
        followers=None,
        following=None,
        confidence="HIGH",
        reason="",
    ):
        """Persist an alert before attempting delivery."""
        await self.ensure_pending_table()

        await self.db.conn.execute(
            """
            INSERT OR REPLACE INTO pending_notifications
                (
                    account_id, owner_id, username, alert_type,
                    detected_at, duration, price_usd, confidence,
                    reason, screenshot, followers, following, created_at
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account["id"],
                account["owner_id"],
                account["username"],
                alert_type,
                detected_at,
                duration,
                float(account["price_usd"] or 0),
                confidence,
                reason,
                screenshot,
                followers,
                following,
                utcnow_dt().isoformat(),
            ),
        )
        await self.db.conn.commit()

        log.info(
            "Notification queued for @%s (%s).",
            account["username"],
            alert_type,
        )

    async def delete_pending_notification(self, account_id):
        try:
            await self.db.conn.execute(
                """
                DELETE FROM pending_notifications
                WHERE account_id=?
                """,
                (account_id,),
            )
            await self.db.conn.commit()
        except Exception:
            log.exception(
                "Failed to remove pending notification for account %s.",
                account_id,
            )

    async def pending_notifications(self):
        await self.ensure_pending_table()

        cursor = await self.db.conn.execute(
            """
            SELECT *
            FROM pending_notifications
            ORDER BY created_at ASC
            """
        )
        return await cursor.fetchall()

    async def retry_pending_notifications(self):
        """Retry undelivered alerts without creating duplicate status events."""
        if not self.bot.is_ready():
            return

        try:
            rows = await self.pending_notifications()
        except Exception:
            log.exception("Could not read pending notification queue.")
            return

        for row in rows:
            try:
                delivered = await self.deliver_pending_notification(row)

                if delivered:
                    await self.delete_pending_notification(row["account_id"])

                    account = await self.db.get_account(
                        row["owner_id"],
                        row["username"],
                    )

                    if account and row["alert_type"] == "RESTORED":
                        await self.db.set_monitoring_state(
                            account["id"],
                            monitoring_active=False,
                            recovery_watch=False,
                        )

            except Exception:
                log.exception(
                    "Pending notification retry failed for @%s.",
                    row["username"],
                )

    async def resolve_notification_duration(self, row):
        """Return the best available event duration in seconds."""
        value = row["duration"]
        if value is not None:
            try:
                return max(0, int(float(value)))
            except (TypeError, ValueError):
                pass

        # RESTORED: use the stored unavailable_since timestamp.
        if row["alert_type"] == "RESTORED":
            try:
                cur = await self.db.conn.execute(
                    "SELECT unavailable_since, first_seen_at FROM accounts WHERE id=?",
                    (row["account_id"],),
                )
                account = await cur.fetchone()
                start_value = (
                    account["unavailable_since"] if account else None
                )
                if start_value:
                    start = parse_iso(start_value)
                    end = parse_iso(row["detected_at"]) or utcnow_dt()
                    if start and end:
                        return max(0, int((end - start).total_seconds()))
            except Exception:
                log.exception(
                    "Could not recover RESTORED duration for @%s",
                    row["username"],
                )

        # BANNED fallback: use account first_seen_at -> detected_at.
        try:
            cur = await self.db.conn.execute(
                "SELECT first_seen_at FROM accounts WHERE id=?",
                (row["account_id"],),
            )
            account = await cur.fetchone()
            first_seen = parse_iso(
                account["first_seen_at"] if account else None
            )
            detected = parse_iso(row["detected_at"])
            if first_seen and detected:
                return max(0, int((detected - first_seen).total_seconds()))
        except Exception:
            log.exception(
                "Could not recover notification duration for @%s",
                row["username"],
            )

        return None

    async def deliver_pending_notification(self, row):
        """Deliver one queued alert. True means Discord accepted it."""
        alert_type = row["alert_type"]

        restored = alert_type == "RESTORED"

        followers = row["followers"] or "Unknown"
        following = row["following"] or "Unknown"

        # Older queued notifications may contain Unknown stats. If the
        # current rendered result is available, extract them again.
        if followers == "Unknown" or following == "Unknown":
            try:
                refreshed = await self.browser_check(row["username"])
                fresh_followers, fresh_following = extract_profile_stats(
                    refreshed.text
                )
                if followers == "Unknown":
                    followers = fresh_followers
                if following == "Unknown":
                    following = fresh_following
            except Exception:
                pass


        if restored:
            title = f"Account Recovered | @{row['username']} 🏆✅"
            color = discord.Color.green()
        else:
            title = f"Account Banned | @{row['username']} 🚨❌"
            color = discord.Color.red()

        # The customer does not want direct @mentions in alerts.
        # "Time Taken" is shown for BOTH event types:
        # - RESTORED: time the account stayed unavailable.
        # - BANNED: time from first-seen/monitoring start to the ban event.
        duration = await self.resolve_notification_duration(row)

        embed = discord.Embed(
            title=title,
            color=color,
        )

        event_time_label = (
            "**Unbanned at:**"
            if restored
            else "📅 **Banned at:**"
        )

        embed.description = (
            f"**Followers:** {followers} | **Following:** {following}\n"
            f"💵 **Service Value:** ${float(row['price_usd'] or 0):.2f}\n"
            f"⏱️ **Time Taken:** {format_duration(duration)}\n"
            f"{event_time_label} {format_datetime(row['detected_at'])}"
        )

        owner_id = row["owner_id"]
        screenshot = row["screenshot"]

        # Preferred route: configured customer channel.
        channel = await self.get_notification_channel(owner_id)

        if channel:
            try:
                if restored and screenshot and os.path.exists(screenshot):
                    filename = f"{row['username']}_restored.png"
                    file = discord.File(
                        screenshot,
                        filename=filename,
                    )
                    embed.set_image(
                        url=f"attachment://{filename}"
                    )
                    await channel.send(
                        embed=embed,
                        file=file,
                    )
                else:
                    await channel.send(
                        embed=embed,
                    )

                log.info(
                    "%s notification delivered for @%s.",
                    alert_type,
                    row["username"],
                )
                return True

            except discord.Forbidden:
                log.warning(
                    "Cannot send %s alert in configured channel for @%s.",
                    alert_type,
                    row["username"],
                )
            except discord.HTTPException as exc:
                log.warning(
                    "%s channel notification failed for @%s: %s",
                    alert_type,
                    row["username"],
                    exc,
                )

        # Fallback: DM.
        user = await self.get_owner(owner_id)

        if user:
            try:
                if restored and screenshot and os.path.exists(screenshot):
                    filename = f"{row['username']}_restored.png"
                    file = discord.File(
                        screenshot,
                        filename=filename,
                    )
                    embed.set_image(
                        url=f"attachment://{filename}"
                    )
                    await user.send(
                        embed=embed,
                        file=file,
                    )
                else:
                    await user.send(embed=embed)

                log.info(
                    "%s notification delivered by DM for @%s.",
                    alert_type,
                    row["username"],
                )
                return True

            except discord.Forbidden:
                log.warning(
                    "DM blocked for owner %s.",
                    owner_id,
                )
            except discord.HTTPException as exc:
                log.warning(
                    "%s DM failed for owner %s: %s",
                    alert_type,
                    owner_id,
                    exc,
                )

        log.warning(
            "%s alert remains queued for @%s; "
            "no usable notification route.",
            alert_type,
            row["username"],
        )
        return False

    # =====================================================
    # MAIN LOOP
    # =====================================================

    async def loop(self):

        while self.running:

            started = (
                asyncio
                .get_running_loop()
                .time()
            )

            try:

                await self.db.deactivate_expired()

                # Never lose a confirmed customer alert because Discord was
                # temporarily disconnected or the DM/channel was unavailable.
                await self.retry_pending_notifications()

                accounts = await self.db.all_accounts()

                # ---------------------------------------------------------
                # RENDER DIAGNOSTIC LOGGING
                # ---------------------------------------------------------
                # This tells us whether the deployed instance actually has
                # monitoring records in its SQLite database.
                log.info(
                    "DATABASE MONITOR: %s account(s) loaded.",
                    len(accounts),
                )

                for account in accounts:
                    log.info(
                        "DATABASE ACCOUNT: id=%s owner=%s @%s status=%s "
                        "monitoring_active=%s recovery_watch=%s",
                        account["id"],
                        account["owner_id"],
                        account["username"],
                        account["status"],
                        account["monitoring_active"],
                        account["recovery_watch"],
                    )

                # De-duplicate records by owner + username for this tick.
                # Older databases can contain duplicate rows for the same
                # Instagram username; checking both creates conflicting
                # confirmation counters and noisy logs.
                unique_accounts = []
                seen_accounts = set()

                for account in accounts:
                    key = (
                        account["owner_id"],
                        str(account["username"]).strip().lstrip("@").lower(),
                    )
                    if key in seen_accounts:
                        continue
                    seen_accounts.add(key)
                    unique_accounts.append(account)

                if unique_accounts:

                    log.info(
                        "MONITORING TICK: checking %s unique account(s).",
                        len(unique_accounts),
                    )

                    # Recovery-watch accounts are deliberately included in
                    # db.all_accounts(). Therefore an account that recovered
                    # while the bot was offline is checked immediately on the
                    # first monitoring tick after startup.
                    results = await asyncio.gather(
                        *(self.check_one(account) for account in unique_accounts),
                        return_exceptions=True,
                    )

                    failures = sum(
                        1 for result in results
                        if isinstance(result, Exception)
                    )
                    if failures:
                        log.warning(
                            "Monitoring tick completed with %s account "
                            "check failure(s) out of %s.",
                            failures,
                            len(accounts),
                        )

            except Exception:

                log.exception(
                    "Monitoring tick failed"
                )

            elapsed = (
                asyncio
                .get_running_loop()
                .time()
                - started
            )

            await asyncio.sleep(
                max(
                    0,
                    self.interval - elapsed,
                )
            )

    # =====================================================
    # BROWSER CHECK
    # =====================================================

    async def browser_check(self, username):

        async with self.browser_sem:

            page = None

            try:

                if not await self.ensure_browser():
                    return BrowserResult(
                        Status.UNKNOWN,
                        "LOW",
                        "Browser is temporarily unavailable",
                    )

                page = await self.browser_context.new_page()

                url = (
                    f"https://www.instagram.com/"
                    f"{username}/"
                )

                response = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self.timeout_seconds * 1000,
                )

                await page.wait_for_timeout(750)

                title = await page.title()

                try:

                    body_text = await page.locator(
                        "body"
                    ).inner_text(
                        timeout=10000
                    )

                except Exception:

                    body_text = ""

                text = (
                    body_text or ""
                ).lower()

                title_lower = (
                    title or ""
                ).lower()

                status_code = (
                    response.status
                    if response
                    else 0
                )

                # =================================================
                # UNAVAILABLE / BANNED
                # =================================================

                unavailable_markers = [
                    "page isn't available",
                    "page isn’t available",
                    "page isnt available",
                    "page is not available",
                    "this page isn't available",
                    "this page isn’t available",
                    "this page isnt available",
                    "this page is not available",
                    "profile isn't available",
                    "profile isn’t available",
                    "profile isnt available",
                    "profile is not available",
                    "the link may be broken",
                    "the link you followed may be broken",
                    "the profile may have been removed",
                    "the page may have been removed",
                    "sorry, this page isn't available",
                    "sorry, this page isn’t available",
                ]

                if any(
                    marker in text
                    or marker in title_lower
                    for marker in unavailable_markers
                ):

                    return BrowserResult(
                        Status.UNAVAILABLE,
                        "HIGH",
                        "Clear unavailable-page signal",
                        title,
                        body_text,
                    )

                # =================================================
                # ACTIVE PROFILE
                # =================================================

                active_signals = []

                if (
                    "instagram photos and videos"
                    in title_lower
                ):
                    active_signals.append(
                        "Instagram profile title"
                    )

                if "followers" in text:
                    active_signals.append("followers")

                if "following" in text:
                    active_signals.append("following")

                if "posts" in text:
                    active_signals.append("posts")

                if username.lower() in text:
                    active_signals.append("username")

                if (
                    len(active_signals) >= 2
                    and len(body_text.strip()) > 100
                ):

                    return BrowserResult(
                        Status.ACTIVE,
                        "HIGH",
                        "Browser-rendered public profile detected",
                        title,
                        body_text,
                    )

                # =================================================
                # EMPTY / NOT-YET-RENDERED PAGE
                # =================================================
                # Instagram can occasionally return a shell with an empty
                # body. Do not immediately classify it as UNKNOWN. Give the
                # same page a couple of short reload attempts first.
                if (
                    title.strip().lower() == "instagram"
                    and len(body_text.strip()) == 0
                ):
                    for retry in range(2):
                        try:
                            await page.reload(
                                wait_until="domcontentloaded",
                                timeout=self.timeout_seconds * 1000,
                            )
                            await page.wait_for_timeout(1200)

                            title = await page.title()

                            try:
                                body_text = await page.locator(
                                    "body"
                                ).inner_text(timeout=5000)
                            except Exception:
                                body_text = ""

                            text = (body_text or "").lower()
                            title_lower = (title or "").lower()

                            # Re-run the strongest status checks after the
                            # reload. This prevents a temporary empty response
                            # from becoming a false UNKNOWN.
                            unavailable_markers = [
                                "sorry, this page isn't available",
                                "page isn't available",
                                "the link you followed may be broken",
                                "user not found",
                                "profile isn't available",
                                "this account is unavailable",
                            ]

                            if any(marker in text for marker in unavailable_markers):
                                return BrowserResult(
                                    Status.UNAVAILABLE,
                                    "HIGH",
                                    "Clear unavailable-page signal after retry",
                                    title,
                                    body_text,
                                )

                            active_signals = 0
                            if username.lower() in text:
                                active_signals += 1
                            if "followers" in text:
                                active_signals += 1
                            if "following" in text:
                                active_signals += 1
                            if "posts" in text:
                                active_signals += 1

                            if active_signals >= 2 and len(body_text.strip()) > 100:
                                return BrowserResult(
                                    Status.ACTIVE,
                                    "HIGH",
                                    "Profile rendered after retry",
                                    title,
                                    body_text,
                                )

                            # If Instagram returns a useful non-empty page,
                            # continue through the normal classifier instead
                            # of treating the original empty shell as final.
                            if len(body_text.strip()) > 100:
                                break

                        except Exception:
                            continue

                    if len((body_text or "").strip()) == 0:
                        return BrowserResult(
                            Status.UNKNOWN,
                            "LOW",
                            "Instagram page remained empty after retries",
                            title,
                            body_text,
                        )

                # =================================================
                # LOGIN / CHALLENGE / RATE LIMIT
                # =================================================

                ambiguous_markers = [
                    "challenge_required",
                    "challenge required",
                    "checkpoint_required",
                    "checkpoint required",
                    "please wait a few minutes",
                    "temporarily blocked",
                    "rate limit",
                    "try again later",
                    "something went wrong",
                ]

                if any(
                    marker in text
                    for marker in ambiguous_markers
                ):

                    return BrowserResult(
                        Status.UNKNOWN,
                        "LOW",
                        "Login/challenge/rate-limit signal",
                        title,
                        body_text,
                    )

                # =================================================
                # HTTP 429 RATE LIMIT
                # =================================================
                # A 429 is NOT proof that the account is unavailable.
                # Give Instagram one controlled retry after a short backoff.
                # Only classify the retry from actual page evidence.
                if status_code == 429:
                    log.warning(
                        "@%s -> HTTP 429 rate limited; waiting before one retry.",
                        username,
                    )

                    await page.wait_for_timeout(3000)

                    try:
                        retry_response = await page.goto(
                            url,
                            wait_until="domcontentloaded",
                            timeout=self.timeout_seconds * 1000,
                        )
                        await page.wait_for_timeout(1500)

                        retry_title = await page.title()
                        try:
                            retry_body = await page.locator("body").inner_text(
                                timeout=10000
                            )
                        except Exception:
                            retry_body = ""

                        retry_text = (retry_body or "").lower()
                        retry_title_lower = (retry_title or "").lower()
                        retry_status = (
                            retry_response.status if retry_response else 0
                        )

                        retry_unavailable = [
                            "page isn't available",
                            "page isn’t available",
                            "page is not available",
                            "this page isn't available",
                            "this page isn’t available",
                            "profile isn't available",
                            "profile isn’t available",
                            "the link you followed may be broken",
                            "the page may have been removed",
                            "user not found",
                        ]

                        if any(
                            marker in retry_text or marker in retry_title_lower
                            for marker in retry_unavailable
                        ):
                            return BrowserResult(
                                Status.UNAVAILABLE,
                                "HIGH",
                                "Clear unavailable-page signal after 429 retry",
                                retry_title,
                                retry_body,
                            )

                        retry_signals = 0
                        if "instagram photos and videos" in retry_title_lower:
                            retry_signals += 1
                        if "followers" in retry_text:
                            retry_signals += 1
                        if "following" in retry_text:
                            retry_signals += 1
                        if "posts" in retry_text:
                            retry_signals += 1
                        if username.lower() in retry_text:
                            retry_signals += 1

                        if retry_signals >= 2 and len(retry_body.strip()) > 100:
                            return BrowserResult(
                                Status.ACTIVE,
                                "HIGH",
                                "Browser-rendered public profile detected after 429 retry",
                                retry_title,
                                retry_body,
                            )

                        log.warning(
                            "@%s -> still rate limited/no reliable evidence after retry "
                            "(HTTP %s); keeping UNKNOWN.",
                            username,
                            retry_status or 429,
                        )

                        return BrowserResult(
                            Status.UNKNOWN,
                            "LOW",
                            "Instagram rate limited the request (HTTP 429)",
                            retry_title,
                            retry_body,
                        )

                    except Exception:
                        return BrowserResult(
                            Status.UNKNOWN,
                            "LOW",
                            "Instagram rate limited the request (HTTP 429)",
                            title,
                            body_text,
                        )

                # =================================================
                # HTTP ERRORS
                # =================================================

                if status_code == 404:

                    return BrowserResult(
                        Status.UNAVAILABLE,
                        "HIGH",
                        "HTTP 404",
                        title,
                        body_text,
                    )

                if status_code in (
                    401,
                    403,
                    500,
                    502,
                    503,
                    504,
                ):

                    return BrowserResult(
                        Status.UNKNOWN,
                        "LOW",
                        f"HTTP {status_code}",
                        title,
                        body_text,
                    )

                return BrowserResult(
                    Status.UNKNOWN,
                    "LOW",
                    "Browser could not establish reliable profile status",
                    title,
                    body_text,
                )

            except Exception as exc:

                error_text = str(exc).lower()

                # =================================================
                # DNS / NETWORK / TIMEOUT
                # =================================================

                temporary_errors = (
                    "err_name_not_resolved",
                    "err_connection_reset",
                    "err_connection_closed",
                    "err_connection_refused",
                    "err_timed_out",
                    "err_network_changed",
                    "err_internet_disconnected",
                    "timeout",
                    "timed out",
                    "network",
                )

                if any(
                    error in error_text
                    for error in temporary_errors
                ):

                    log.debug(
                        "@%s → temporary network/DNS failure",
                        username,
                    )

                    return BrowserResult(
                        Status.UNKNOWN,
                        "LOW",
                        "Temporary network/DNS failure",
                    )

                # Do NOT print the complete Playwright traceback.
                log.warning(
                    "@%s → browser check failed: %s",
                    username,
                    type(exc).__name__,
                )

                return BrowserResult(
                    Status.UNKNOWN,
                    "LOW",
                    "Temporary browser failure",
                )

            finally:

                try:
                    await page.close()
                except Exception:
                    pass

    # =====================================================
    # CHECK ACCOUNT
    # =====================================================

    async def check_one(self, account):

        username = account["username"]

        log.info(
            "CHECKING INSTAGRAM: @%s (account_id=%s)",
            username,
            account["id"],
        )

        result = await self.browser_check(
            username
        )

        log.info(
            "@%s -> %s (%s) - %s",
            username,
            result.status.value,
            result.confidence,
            result.reason,
        )

        # =================================================
        # UNKNOWN
        # =================================================

        if result.status == Status.UNKNOWN:

            self.confirmations.pop(
                account["id"],
                None,
            )

            return

        # =================================================
        # CONFIRMATION
        # =================================================

        account_id = account["id"]

        pending = self.confirmations.get(
            account_id
        )

        if (
            pending
            and pending["status"] == result.status
        ):

            pending["count"] += 1

        else:

            pending = {
                "status": result.status,
                "count": 1,
            }

            self.confirmations[
                account_id
            ] = pending

        log.info(
            "Account %s pending %s: %s/%s",
            account_id,
            result.status.value,
            pending["count"],
            self.confirmation_required,
        )

        if (
            pending["count"]
            < self.confirmation_required
        ):

            return

        self.confirmations.pop(
            account_id,
            None,
        )

        # =================================================
        # REFRESH ACCOUNT
        # =================================================

        current = await self.db.get_account(
            account["owner_id"],
            username,
        )

        if not current:
            return

        old_status = current["status"]

        new_status = result.status.value

        if old_status == new_status:
            return

        detected_at = utcnow_dt().isoformat()

        updated = await self.db.update_check(
            account_id,
            new_status,
        )

        if not updated:
            return

        (
            old_account,
            previous_status,
            confirmed_status,
            detected_at,
        ) = updated

        # =================================================
        # ACTIVE -> UNAVAILABLE
        # =================================================

        if confirmed_status == Status.UNAVAILABLE.value:

            # Persist the first confirmed unavailable timestamp even when the
            # database record was created before recovery-watch support was
            # added. This timestamp survives bot restarts.
            await self.db.mark_unavailable(
                account_id,
                detected_at,
            )

            # A confirmed unavailable account should no longer be part of the
            # customer's active list, but must remain in hidden recovery-watch
            # so an ACTIVE result after a bot restart can trigger RESTORED.
            await self.db.set_monitoring_state(
                account_id,
                monitoring_active=False,
                recovery_watch=True,
            )

            # Only create a BANNED event/notification when this is an actual
            # transition from ACTIVE -> UNAVAILABLE. If the account was already
            # stored as UNAVAILABLE, do not generate duplicate ban alerts.
            if previous_status != Status.ACTIVE.value:
                return

            await self.db.add_event(
                old_account,
                "BAN_LIKE",
                previous_status,
                confirmed_status,
                detected_at,
            )

            followers, following = extract_profile_stats(result.text)

            await self.queue_notification(
                old_account,
                "BANNED",
                detected_at,
                followers=followers,
                following=following,
                confidence=result.confidence,
                reason=result.reason,
            )

            delivered = await self.send_banned_alert(
                old_account,
                result,
                detected_at,
            )

            if delivered:
                await self.delete_pending_notification(account_id)
                log.info(
                    "BANNED alert delivered for @%s; account removed from "
                    "active list and placed on hidden recovery watch.",
                    old_account["username"],
                )
            else:
                log.warning(
                    "BANNED alert for @%s queued for retry; account removed "
                    "from active list and kept on hidden recovery watch.",
                    old_account["username"],
                )

            return

        # =================================================
        # UNAVAILABLE -> ACTIVE
        # =================================================

        if (
            previous_status == Status.UNAVAILABLE.value
            and
            confirmed_status == Status.ACTIVE.value
        ):

            await self.db.mark_restored(
                account_id,
                detected_at,
            )

            # Calculate the exact time the account stayed unavailable.
            # Prefer unavailable_since; fall back to last_changed_at.
            duration = None

            unavailable_value = (
                old_account["unavailable_since"]
                or old_account["last_changed_at"]
            )

            start = parse_iso(unavailable_value)

            if start:
                end = utcnow_dt()

                # Normalize timezone safely.
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)

                duration = max(
                    0,
                    int((end - start).total_seconds())
                )

            log.info(
                "RESTORED DURATION: @%s start=%s end=%s duration=%ss",
                username,
                unavailable_value,
                detected_at,
                duration,
            )

            screenshot = None

            if self.screenshot_enabled:

                try:

                    screenshot = (
                        await capture_public_profile(
                            username
                        )
                    )

                except Exception:

                    log.warning(
                        "Screenshot capture failed "
                        "for @%s",
                        username,
                    )

            await self.db.add_event(
                old_account,
                "UNBAN_LIKE",
                previous_status,
                confirmed_status,
                detected_at,
                duration,
                screenshot,
            )

            followers, following = extract_profile_stats(result.text)

            await self.queue_notification(
                old_account,
                "RESTORED",
                detected_at,
                duration=duration,
                screenshot=screenshot,
                followers=followers,
                following=following,
                confidence=result.confidence,
                reason=result.reason,
            )

            delivered = await self.send_restored_alert(
                old_account,
                result,
                detected_at,
                duration,
                screenshot,
            )

            # A restored status is also a status change: remove the account
            # from all active/recovery monitoring immediately. The notification
            # remains queued if Discord is temporarily unavailable.
            await self.db.set_monitoring_state(
                account_id,
                monitoring_active=False,
                recovery_watch=False,
            )
            self.confirmations.pop(account_id, None)

            if delivered:
                await self.delete_pending_notification(account_id)
                log.info(
                    "RESTORED alert delivered for @%s; account removed from "
                    "monitoring.",
                    old_account["username"],
                )
            else:
                log.warning(
                    "RESTORED alert for @%s queued for retry; account already "
                    "removed from monitoring.",
                    old_account["username"],
                )

    # =====================================================
    # REMOVE FROM MONITORING
    # =====================================================

    async def remove_from_monitoring(self, account):

        try:

            removed = await self.db.remove_account(
                account["owner_id"],
                account["username"],
            )

            self.confirmations.pop(
                account["id"],
                None,
            )

            if removed:

                log.info(
                    "Account @%s removed from active "
                    "monitoring after confirmed status change.",
                    account["username"],
                )

            else:

                log.warning(
                    "Account @%s was already removed "
                    "from active monitoring.",
                    account["username"],
                )

        except Exception:

            log.exception(
                "Failed to remove @%s from monitoring",
                account["username"],
            )

    # =====================================================
    # GET NOTIFICATION CHANNEL
    # =====================================================

    async def get_notification_channel(self, owner_id):

        try:

            await self.db.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS
                notification_channels (
                    owner_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL
                )
                """
            )

            await self.db.conn.commit()

            cursor = await self.db.conn.execute(
                """
                SELECT guild_id, channel_id
                FROM notification_channels
                WHERE owner_id=?
                """,
                (owner_id,),
            )

            row = await cursor.fetchone()

            if not row:
                return None

            guild = self.bot.get_guild(
                row["guild_id"]
            )

            if not guild:
                return None

            channel = guild.get_channel(
                row["channel_id"]
            )

            if not channel:
                try:
                    channel = await self.bot.fetch_channel(
                        row["channel_id"]
                    )
                except Exception:
                    channel = None

            if not channel:
                try:
                    channels = await guild.fetch_channels()
                    for candidate in channels:
                        if candidate.id == row["channel_id"]:
                            channel = candidate
                            break
                except Exception:
                    channel = None

            if not channel or not hasattr(channel, "send"):
                return None

            return channel

        except Exception:

            log.exception(
                "Failed to get notification channel "
                "for owner %s",
                owner_id,
            )

            return None

    # =====================================================
    # GET CLIENT
    # =====================================================

    async def get_owner(self, owner_id):

        try:

            user = self.bot.get_user(
                owner_id
            )

            if user:
                return user

            return await self.bot.fetch_user(
                owner_id
            )

        except Exception:

            return None

    # =====================================================
    # SEND BANNED ALERT
    # =====================================================

    async def send_banned_alert(
        self,
        account,
        result,
        detected_at,
    ):
        """Deliver the queued banned alert."""
        cursor = await self.db.conn.execute(
            """
            SELECT *
            FROM pending_notifications
            WHERE account_id=?
            """,
            (account["id"],),
        )
        row = await cursor.fetchone()

        if not row:
            followers, following = extract_profile_stats(getattr(result, "text", ""))

            await self.queue_notification(
                account,
                "BANNED",
                detected_at,
                followers=followers,
                following=following,
                confidence=result.confidence,
                reason=result.reason,
            )
            cursor = await self.db.conn.execute(
                """
                SELECT *
                FROM pending_notifications
                WHERE account_id=?
                """,
                (account["id"],),
            )
            row = await cursor.fetchone()

        if not row:
            return False

        return await self.deliver_pending_notification(row)

    # =====================================================
    # SEND RESTORED ALERT
    # =====================================================

    async def send_restored_alert(
        self,
        account,
        result,
        detected_at,
        duration,
        screenshot=None,
    ):
        """Deliver the queued restored alert."""
        cursor = await self.db.conn.execute(
            """
            SELECT *
            FROM pending_notifications
            WHERE account_id=?
            """,
            (account["id"],),
        )
        row = await cursor.fetchone()

        if not row:
            followers, following = extract_profile_stats(getattr(result, "text", ""))

            await self.queue_notification(
                account,
                "RESTORED",
                detected_at,
                duration=duration,
                screenshot=screenshot,
                followers=followers,
                following=following,
                confidence=result.confidence,
                reason=result.reason,
            )
            cursor = await self.db.conn.execute(
                """
                SELECT *
                FROM pending_notifications
                WHERE account_id=?
                """,
                (account["id"],),
            )
            row = await cursor.fetchone()

        if not row:
            return False

        return await self.deliver_pending_notification(row)
