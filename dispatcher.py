
import os
import sys
import json
import time
import requests
import pytz

from datetime import datetime, timedelta
from telegram import send_telegram_message


# ============================================================
# Configuration
# ============================================================

JST = pytz.timezone("Asia/Tokyo")
UTC = pytz.UTC

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
TARGET_REPO = os.getenv("TARGET_REPO")
GITHUB_REF_NAME = os.getenv("GITHUB_REF_NAME", "main")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

if not GITHUB_TOKEN or not TARGET_REPO:
    raise RuntimeError(
        "Missing GITHUB_TOKEN or TARGET_REPO environment variable."
    )

DOWNLOAD_WORKFLOW_URL = (
    f"https://api.github.com/repos/{TARGET_REPO}"
    "/actions/workflows/download.yml/dispatches"
)

GITHUB_RUNS_URL = (
    f"https://api.github.com/repos/{TARGET_REPO}"
    "/actions/runs"
)

API_POLL_INTERVAL = 60
DISPATCH_RETRY_INTERVAL = 60
MAX_DISPATCH_ATTEMPTS = 5

REQUEST_TIMEOUT = 15

SUCCESS_COOLDOWN = timedelta(hours=2)
MAX_SCHEDULE_AGE = timedelta(hours=3)

DOWNLOAD_WORKFLOW_NAME = "Download stream for"


# ============================================================
# HTTP Sessions
# ============================================================

github_session = requests.Session()

github_session.headers.update({
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "X-GitHub-Api-Version": "2022-11-28",
})

showroom_session = requests.Session()


# ============================================================
# Logging and Telegram
# ============================================================

def log(message: str):
    current = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{current} JST] {message}", flush=True)


def notify(message: str):
    if not TELEGRAM_BOT_TOKEN:
        return

    try:
        send_telegram_message(
            TELEGRAM_BOT_TOKEN,
            TELEGRAM_CHAT_ID,
            message,
        )
    except Exception as e:
        log(f"[TELEGRAM ERROR] {e}")


# ============================================================
# Runtime Management
# ============================================================

def get_run_deadline(now: datetime) -> datetime:
    """
    Determine the runtime deadline.

    Normal runs:
        Stop at the next hourly :50 boundary.

    Final run:
        22:50 JST -> stop at 00:00 JST.

    Runs starting outside the scheduled window:
        Stop at the next hourly :50 boundary.
    """

    midnight = (
        now.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        + timedelta(days=1)
    )

    # Final scheduled run.
    if now.hour == 22 and now.minute >= 50:
        return midnight

    # No normal monitoring after midnight.
    if now.hour >= 23:
        return now

    next_boundary = now.replace(
        minute=50,
        second=0,
        microsecond=0,
    )

    if next_boundary <= now:
        next_boundary += timedelta(hours=1)

    return next_boundary


# ============================================================
# GitHub Actions API
# ============================================================

def get_workflow_runs():
    """
    Fetch recent GitHub Actions runs.

    Returns:
        list: Successfully retrieved workflow runs.
        None: API request failed.
    """

    try:
        response = github_session.get(
            GITHUB_RUNS_URL,
            params={
                "per_page": 100,
            },
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        return response.json().get(
            "workflow_runs",
            [],
        )

    except Exception as e:
        log(f"[GITHUB RUNS ERROR] {e}")
        return None


def parse_github_timestamp(value):
    if not value:
        return None

    try:
        return datetime.strptime(
            value,
            "%Y-%m-%dT%H:%M:%SZ",
        ).replace(tzinfo=UTC)

    except (ValueError, TypeError):
        return None


def find_existing_download(url_key, runs):
    """
    Check whether a download should be skipped.

    Returns:
        active:
            A queued or in-progress download exists.

        success:
            A successful download completed within cooldown.

        None:
            No blocking download exists.
    """

    now_utc = datetime.now(UTC)

    for run in runs:

        title = run.get("display_title", "")

        expected_title = (
            f"{DOWNLOAD_WORKFLOW_NAME} {url_key}"
        )

        if title != expected_title:
            continue

        status = run.get("status")
        conclusion = run.get("conclusion")

        if status in ("queued", "in_progress"):
            return "active"

        if (
            status == "completed"
            and conclusion == "success"
        ):

            created_at = parse_github_timestamp(
                run.get("created_at")
            )

            if (
                created_at is not None
                and now_utc - created_at < SUCCESS_COOLDOWN
            ):
                return "success"

    return None


def dispatch_download(url_key):
    """
    Trigger download workflow.

    Returns True only when GitHub accepts the dispatch.
    """

    payload = {
        "ref": GITHUB_REF_NAME,
        "inputs": {
            "url_key": str(url_key),
        },
    }

    try:
        response = github_session.post(
            DOWNLOAD_WORKFLOW_URL,
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        log(
            f"[WORKFLOW DISPATCH SUCCESS] "
            f"{url_key} - HTTP {response.status_code}"
        )

        return True

    except requests.RequestException as e:

        log(
            f"[WORKFLOW DISPATCH ERROR] "
            f"{url_key}: {e}"
        )

        return False


# ============================================================
# SHOWROOM API
# ============================================================

def fetch_room(room_link):
    room_api = (
        f"https://public-api.showroom-cdn.com/room/{room_link}"
    )

    try:

        response = showroom_session.get(
            room_api,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        result = response.json()

        if not isinstance(result, dict):
            return None

        # Preserve original NekoJita filtering.
        if (
            "nekojita" in room_api
            and "乃木坂" not in result.get("name", "")
        ):
            return None

        return result

    except Exception as e:

        log(
            f"[SHOWROOM API ERROR] "
            f"{room_link}: {e}"
        )

        return None


# ============================================================
# Schedule Processing
# ============================================================

def get_target_time(timestamp):
    """
    Convert scheduled timestamp to download trigger time.

    Trigger 15 minutes before scheduled start.
    """

    try:

        scheduled_time = datetime.fromtimestamp(
            int(timestamp),
            JST,
        )

        return scheduled_time - timedelta(minutes=15)

    except (ValueError, TypeError, OverflowError):

        return None


def process_room(result, known_schedules):

    url_key = str(
        result.get("url_key", "")
    )

    if not url_key:
        return

    is_live = result.get("is_live")
    next_live = result.get("next_live_schedule")

    if is_live:
        timestamp = "LIVE"

    elif next_live:
        timestamp = str(next_live)

    else:
        # Do not erase previously known schedules just because
        # the API temporarily returns no schedule.
        return

    if known_schedules.get(url_key) == timestamp:
        return

    old_timestamp = known_schedules.get(url_key)

    known_schedules[url_key] = timestamp

    log(
        f"[STATE CHANGE] {url_key}: "
        f"{old_timestamp} -> {timestamp}"
    )

    if timestamp == "LIVE":

        time_str = "LIVE NOW"

    else:

        scheduled_time = datetime.fromtimestamp(
            int(timestamp),
            JST,
        )

        time_str = scheduled_time.strftime(
            "%Y-%m-%d %H:%M"
        )

    log(
        f"[NEW SCHEDULE/LIVE DETECTED] "
        f"{result.get('name', url_key)}: {time_str}"
    )

    notify(
        f"{result.get('name', url_key)}\n{time_str}"
    )


# ============================================================
# Dispatch Decision
# ============================================================

def should_dispatch(timestamp, now):

    if timestamp == "LIVE":
        return True

    target_time = get_target_time(timestamp)

    if target_time is None:
        return False

    # Ignore old schedules returned by stale API responses.
    if now - target_time > MAX_SCHEDULE_AGE:
        return False

    return now >= target_time


def process_dispatches(
    known_schedules,
    handled_keys,
    attempts,
    next_retry,
    runs,
):

    if runs is None:

        log(
            "[DISPATCH CHECK] GitHub runs unavailable. "
            "Skipping dispatch cycle."
        )

        return

    now = datetime.now(JST)

    for url_key, timestamp in list(
        known_schedules.items()
    ):

        if url_key in handled_keys:
            continue

        if not should_dispatch(timestamp, now):
            continue

        # Check retry delay.
        retry_time = next_retry.get(url_key)

        if retry_time and now < retry_time:
            continue

        # Check existing download runs.
        existing = find_existing_download(
            url_key,
            runs,
        )

        if existing:

            log(
                f"[SKIP DISPATCH] {url_key} - "
                f"Existing download: {existing}"
            )

            handled_keys.add(url_key)
            continue

        current_attempt = attempts.get(
            url_key,
            0,
        )

        if current_attempt >= MAX_DISPATCH_ATTEMPTS:

            log(
                f"[DISPATCH ABANDONED] {url_key} - "
                f"Maximum attempts reached."
            )

            handled_keys.add(url_key)

            notify(
                f"Download dispatch failed after "
                f"{MAX_DISPATCH_ATTEMPTS} attempts:\n"
                f"{url_key}"
            )

            continue

        attempts[url_key] = current_attempt + 1

        log(
            f"[DISPATCH] {url_key} "
            f"(Attempt {attempts[url_key]}/"
            f"{MAX_DISPATCH_ATTEMPTS})"
        )

        if dispatch_download(url_key):

            handled_keys.add(url_key)

            # Prevent duplicate dispatch during the same
            # polling cycle.
            runs.append({
                "display_title": (
                    f"{DOWNLOAD_WORKFLOW_NAME} {url_key}"
                ),
                "status": "queued",
                "conclusion": None,
            })

        else:

            next_retry[url_key] = (
                datetime.now(JST)
                + timedelta(
                    seconds=DISPATCH_RETRY_INTERVAL
                )
            )


# ============================================================
# Main
# ============================================================

def main():

    global TELEGRAM_CHAT_ID

    # --------------------------------------------------------
    # Read configuration
    # --------------------------------------------------------

    with open(
        "data.json",
        "r",
        encoding="utf-8",
    ) as f:

        data = json.load(f)

    TELEGRAM_CHAT_ID = data["channel_id"]

    all_links = (
        data.get("room_link_n", [])
        + data.get("room_link_s", [])
        + data.get("room_link_h", [])
        + data.get("room_link_test", [])
    )

    # Remove duplicates while preserving order.
    all_links = list(
        dict.fromkeys(all_links)
    )

    # --------------------------------------------------------
    # Initialize runtime
    # --------------------------------------------------------

    now = datetime.now(JST)

    deadline = get_run_deadline(now)

    runtime = (
        deadline - now
    ).total_seconds()

    if runtime <= 0:

        log(
            "[EXIT] Dispatcher started outside "
            "the scheduled monitoring window."
        )

        return

    deadline_monotonic = (
        time.monotonic() + runtime
    )

    log("=" * 60)
    log("Dispatcher initialized.")
    log(f"Repository: {TARGET_REPO}")
    log(f"Branch: {GITHUB_REF_NAME}")
    log(f"Monitoring rooms: {len(all_links)}")
    log(
        f"Start: {now.strftime('%Y-%m-%d %H:%M:%S')} JST"
    )
    log(
        f"Deadline: "
        f"{deadline.strftime('%Y-%m-%d %H:%M:%S')} JST"
    )
    log(
        f"Runtime: {runtime / 60:.1f} minutes"
    )
    log("=" * 60)

    # --------------------------------------------------------
    # Runtime state
    # --------------------------------------------------------

    known_schedules = {}

    handled_keys = set()

    attempts = {}

    next_retry = {}

    next_poll = time.monotonic()

    # --------------------------------------------------------
    # Main monitoring loop
    # --------------------------------------------------------

    while time.monotonic() < deadline_monotonic:

        monotonic_now = time.monotonic()

        # ----------------------------------------------------
        # API refresh
        # ----------------------------------------------------

        if monotonic_now >= next_poll:

            poll_started = time.monotonic()

            log(
                "[API REFRESH] Starting refresh cycle."
            )

            runs = get_workflow_runs()

            for room_link in all_links:

                # Do not start additional requests after deadline.
                if (
                    time.monotonic()
                    >= deadline_monotonic
                ):
                    break

                result = fetch_room(room_link)

                if result is None:
                    continue

                process_room(
                    result,
                    known_schedules,
                )

            if (
                time.monotonic()
                >= deadline_monotonic
            ):
                break

            log(
                "[API REFRESH] Completed."
            )

            # Maintain a start-to-start interval of 60 seconds.
            next_poll = max(
                poll_started + API_POLL_INTERVAL,
                time.monotonic(),
            )

            # ------------------------------------------------
            # Dispatch due downloads
            # ------------------------------------------------

            process_dispatches(
                known_schedules,
                handled_keys,
                attempts,
                next_retry,
                runs,
            )

        # ----------------------------------------------------
        # Sleep until next polling cycle
        # ----------------------------------------------------

        remaining = (
            deadline_monotonic
            - time.monotonic()
        )

        if remaining <= 0:
            break

        until_poll = max(
            0,
            next_poll - time.monotonic(),
        )

        time.sleep(
            min(
                10,
                until_poll,
                remaining,
            )
        )

    # --------------------------------------------------------
    # Shutdown
    # --------------------------------------------------------

    log("=" * 60)
    log("[EXIT] Runtime deadline reached.")
    log(
        f"Handled downloads: {len(handled_keys)}"
    )
    log(
        f"Total dispatch attempts: "
        f"{sum(attempts.values())}"
    )
    log("Dispatcher finished.")
    log("=" * 60)


if __name__ == "__main__":

    try:
        main()

    except KeyboardInterrupt:

        log("[INTERRUPTED] Dispatcher stopped.")

        sys.exit(0)

    except Exception as e:

        log(f"[FATAL ERROR] {e}")

        notify(
            f"Dispatcher fatal error:\n{e}"
        )

        raise
