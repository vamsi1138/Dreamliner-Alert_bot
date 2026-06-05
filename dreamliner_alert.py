import argparse
import atexit
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from html import escape
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests
from dotenv import load_dotenv


load_dotenv()

API_URL = os.getenv(
    "DREAMLINER_API_URL",
    "https://api.dreamliner.scaler.com/v1/projects",
)
API_TOKEN = os.getenv("DREAMLINER_API_TOKEN", "")
REFRESH_TOKEN = os.getenv("DREAMLINER_REFRESH_TOKEN", "")
REFRESH_URL = os.getenv(
    "DREAMLINER_REFRESH_URL",
    "https://api.dreamliner.scaler.com/v1/auth/refresh",
)
REFRESH_TOKEN_FIELD = os.getenv("DREAMLINER_REFRESH_TOKEN_FIELD", "refresh_token")
API_PAGE = int(os.getenv("DREAMLINER_API_PAGE", "1"))
API_PAGE_SIZE = int(os.getenv("DREAMLINER_API_PAGE_SIZE", "8"))
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "")
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "30"))
SNAPSHOT_FILE = Path(os.getenv("SNAPSHOT_FILE", os.getenv("STATE_FILE", "last_state.json")))
REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "20"))
DEBUG = os.getenv("DEBUG", "false").lower() in {"1", "true", "yes", "on"}
CONSECUTIVE_FAILURE_LIMIT = int(os.getenv("CONSECUTIVE_FAILURE_LIMIT", "3"))
EMERGENCY_ALERT_INTERVAL_SECONDS = int(os.getenv("EMERGENCY_ALERT_INTERVAL_SECONDS", "43200"))
LOG_FILE_NAME = os.getenv("LOG_FILE", "dreamliner_alert.log").strip()
LOG_FILE = Path(LOG_FILE_NAME) if LOG_FILE_NAME else None
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", "1048576"))
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5"))
SNAPSHOT_VERSION = 2

logger = logging.getLogger("dreamliner_alert")
SESSION = requests.Session()
RUNTIME_STATE = {
    "consecutive_failures": 0,
    "failure_warning_active": False,
    "last_failure_status": None,
    "last_successful_api_poll": None,
    "projects_tracked": 0,
    "refresh_disabled": False,
    "refresh_failed_warning_sent": False,
    "degraded_mode": False,
}


class AuthenticationExpiredError(RuntimeError):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def configure_logging():
    level = logging.DEBUG if DEBUG else logging.INFO
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers = [logging.StreamHandler()]

    if LOG_FILE:
        handlers.append(
            RotatingFileHandler(
                LOG_FILE,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
        )

    for handler in handlers:
        handler.setFormatter(formatter)

    logging.basicConfig(level=level, handlers=handlers)
    logger.info("Debug mode: %s", "enabled" if DEBUG else "disabled")


def now_label():
    return datetime.now().strftime("%d %b %Y, %I:%M %p")


def utc_now():
    return datetime.now(timezone.utc)


def iso_now():
    return utc_now().isoformat()


def parse_iso_datetime(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def interval_due(last_sent_at, interval_seconds):
    last_sent = parse_iso_datetime(last_sent_at)
    if last_sent is None:
        return True

    return utc_now() - last_sent >= timedelta(seconds=interval_seconds)


def bold(text):
    return f"<b>{escape(str(text))}</b>"


def get_count(project, field):
    value = project.get(field)
    return value if value is not None else 0


def normalize_project(raw_project):
    # Keep the snapshot small and stable so comparisons are cheap.
    stats = raw_project.get("task_statistics") or {}
    return {
        "id": raw_project.get("id") or raw_project.get("name", ""),
        "name": raw_project.get("name", "Unknown Project"),
        "project_state": raw_project.get("project_state", "unknown"),
        "created_at": raw_project.get("created_at", ""),
        "updated_at": raw_project.get("updated_at", ""),
        "total": stats.get("total"),
        "draft": stats.get("draft"),
        "approved": stats.get("approved"),
        "in_review": stats.get("in_internal_review"),
    }


def project_key(project):
    return str(project.get("id") or project.get("name", "")).lower()


def load_snapshot():
    if not SNAPSHOT_FILE.exists():
        return {"projects": []}

    with SNAPSHOT_FILE.open("r", encoding="utf-8") as snapshot:
        return json.load(snapshot)


def save_snapshot(
    projects,
    daily_summary_sent_on=None,
    auth_warning_sent_on=None,
    health_check_sent_at=None,
    emergency_auth_sent_at=None,
    token_expiry_epoch=None,
    token_expiry_warnings_sent=None,
):
    with SNAPSHOT_FILE.open("w", encoding="utf-8") as snapshot:
        json.dump(
            {
                "checked_at": iso_now(),
                "snapshot_version": SNAPSHOT_VERSION,
                "daily_summary_sent_on": daily_summary_sent_on,
                "auth_warning_sent_on": auth_warning_sent_on,
                "health_check_sent_at": health_check_sent_at,
                "emergency_auth_sent_at": emergency_auth_sent_at,
                "token_expiry_epoch": token_expiry_epoch,
                "token_expiry_warnings_sent": token_expiry_warnings_sent or [],
                "projects": projects,
            },
            snapshot,
            indent=2,
        )


def send_telegram(message):
    if not BOT_TOKEN or not CHANNEL_ID:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID in .env")

    response = SESSION.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={
            "chat_id": CHANNEL_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    logger.info("Telegram response status: %s", response.status_code)
    response.raise_for_status()


def try_send_telegram(message, description):
    try:
        send_telegram(message)
        logger.info("Telegram message sent: %s", description)
        return True
    except Exception as exc:
        logger.exception("Failed to send Telegram message (%s): %s", description, exc)
        return False


def send_refresh_failed_warning():
    if RUNTIME_STATE["refresh_failed_warning_sent"]:
        logger.info("Refresh failure warning already sent this session")
        return

    message = (
        "⚠️ <b>Dreamliner Refresh Failed</b>\n\n"
        "Refresh token could not obtain a new access token.\n\n"
        "Manual login may be required."
    )
    if try_send_telegram(message, "refresh failed warning"):
        RUNTIME_STATE["refresh_failed_warning_sent"] = True


def disable_refresh_attempts(reason):
    RUNTIME_STATE["refresh_disabled"] = True
    logger.error("Disabling refresh attempts for this session: %s", reason)
    send_refresh_failed_warning()


def extract_token(payload, *names):
    for name in names:
        value = payload.get(name)
        if value:
            return value

    data = payload.get("data")
    if isinstance(data, dict):
        for name in names:
            value = data.get(name)
            if value:
                return value

    return None


def refresh_access_token():
    global API_TOKEN, REFRESH_TOKEN

    if RUNTIME_STATE["refresh_disabled"]:
        logger.warning("Refresh attempt skipped because refresh is disabled for this session")
        return False

    if not REFRESH_TOKEN:
        logger.error("Dreamliner refresh token is not available")
        return False

    logger.info("Attempting Dreamliner access token refresh via %s", REFRESH_URL)
    response = SESSION.post(
        REFRESH_URL,
        json={REFRESH_TOKEN_FIELD: REFRESH_TOKEN},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    logger.info("Dreamliner token refresh response status: %s", response.status_code)

    if response.status_code in {400, 401, 404}:
        disable_refresh_attempts(f"refresh endpoint returned {response.status_code}")
        return False

    response.raise_for_status()
    payload = response.json()
    new_access_token = extract_token(payload, "access_token", "accessToken", "token")
    new_refresh_token = extract_token(payload, "refresh_token", "refreshToken")

    if not new_access_token:
        disable_refresh_attempts("refresh response did not include an access token")
        return False

    API_TOKEN = new_access_token
    if new_refresh_token:
        REFRESH_TOKEN = new_refresh_token

    RUNTIME_STATE["refresh_disabled"] = False
    logger.info("Dreamliner access token refreshed successfully")
    return True


def request_projects():
    if not API_TOKEN:
        raise AuthenticationExpiredError("Set DREAMLINER_API_TOKEN in .env")

    response = SESSION.get(
        API_URL,
        params={"page": API_PAGE, "page_size": API_PAGE_SIZE},
        headers={"Authorization": f"Bearer {API_TOKEN}"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    logger.info("Dreamliner API response status: %s", response.status_code)

    if response.status_code != 401:
        response.raise_for_status()
    return response


def fetch_projects():
    if not API_TOKEN:
        logger.error("Dreamliner access token is not available")
        try:
            refreshed = refresh_access_token()
        except requests.RequestException as exc:
            logger.exception("Dreamliner token refresh request failed: %s", exc)
            refreshed = False
        except ValueError as exc:
            logger.exception("Dreamliner token refresh returned invalid JSON: %s", exc)
            refreshed = False

        if not refreshed:
            raise AuthenticationExpiredError("Dreamliner authentication credentials are missing")

    response = request_projects()

    if response.status_code == 401:
        logger.error("Dreamliner API returned 401 Unauthorized")
        try:
            refreshed = refresh_access_token()
        except requests.RequestException as exc:
            logger.exception("Dreamliner token refresh request failed: %s", exc)
            refreshed = False
        except ValueError as exc:
            logger.exception("Dreamliner token refresh returned invalid JSON: %s", exc)
            refreshed = False

        if not refreshed:
            raise AuthenticationExpiredError("Dreamliner authentication expired")

        response = request_projects()
        if response.status_code == 401:
            raise AuthenticationExpiredError("Dreamliner authentication expired after refresh")

    payload = response.json()
    if DEBUG:
        logger.debug("Dreamliner API response body: %s", json.dumps(payload, indent=2))

    projects = [normalize_project(project) for project in payload.get("data", [])]
    logger.info("Projects detected: %s", len(projects))
    return projects


def send_emergency_auth_expired(snapshot):
    if not interval_due(
        snapshot.get("emergency_auth_sent_at"),
        EMERGENCY_ALERT_INTERVAL_SECONDS,
    ):
        logger.info("Emergency authentication alert throttled")
        return snapshot.get("emergency_auth_sent_at")

    message = (
        "🚨 <b>Dreamliner Authentication Expired</b>\n\n"
        "Monitoring continues in degraded mode.\n\n"
        "Please log in to Dreamliner and update credentials."
    )
    if try_send_telegram(message, "emergency authentication expired"):
        return iso_now()

    return snapshot.get("emergency_auth_sent_at")


def extract_status_code(exc):
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        return status_code

    response = getattr(exc, "response", None)
    if response is not None:
        return response.status_code

    return None


def record_api_success(projects):
    RUNTIME_STATE["consecutive_failures"] = 0
    RUNTIME_STATE["failure_warning_active"] = False
    RUNTIME_STATE["last_failure_status"] = None
    RUNTIME_STATE["last_successful_api_poll"] = now_label()
    RUNTIME_STATE["projects_tracked"] = len(projects)
    RUNTIME_STATE["degraded_mode"] = False


def send_consecutive_failure_warning(status_code):
    message = (
        "⚠️ <b>Dreamliner API Warning</b>\n\n"
        f"{CONSECUTIVE_FAILURE_LIMIT} consecutive API failures detected.\n\n"
        "Status:\n"
        f"{status_code if status_code is not None else 'Unavailable'}"
    )
    try_send_telegram(message, "consecutive API failure warning")


def record_api_failure(snapshot, exc, emergency=False):
    status_code = extract_status_code(exc)
    RUNTIME_STATE["consecutive_failures"] += 1
    RUNTIME_STATE["last_failure_status"] = status_code
    logger.warning(
        "API failure %s/%s. Status: %s",
        RUNTIME_STATE["consecutive_failures"],
        CONSECUTIVE_FAILURE_LIMIT,
        status_code if status_code is not None else "Unavailable",
    )

    if (
        RUNTIME_STATE["consecutive_failures"] >= CONSECUTIVE_FAILURE_LIMIT
        and not RUNTIME_STATE["failure_warning_active"]
    ):
        send_consecutive_failure_warning(status_code)
        RUNTIME_STATE["failure_warning_active"] = True

    if emergency or RUNTIME_STATE["consecutive_failures"] >= CONSECUTIVE_FAILURE_LIMIT:
        RUNTIME_STATE["degraded_mode"] = True
        return send_emergency_auth_expired(snapshot)

    return snapshot.get("emergency_auth_sent_at")


def compare_projects(previous_projects, current_projects):
    previous_by_key = {project_key(project): project for project in previous_projects}
    alerts = []
    changes = []

    for project in current_projects:
        previous = previous_by_key.get(project_key(project))
        project_name = project.get("name", "Unknown Project")

        if previous is None:
            alerts.append(
                "🚨 <b>NEW PROJECT</b>\n"
                f"{bold(project_name)}\n"
                f"Draft: {get_count(project, 'draft')}\n"
                f"Total: {get_count(project, 'total')}"
            )
            changes.append(f"new project: {project_name}")
            continue

        old_draft = previous.get("draft")
        new_draft = project.get("draft")
        if old_draft is None or new_draft is None:
            continue

        if new_draft > old_draft:
            alerts.append(
                "📈 <b>DRAFT INCREASE</b>\n"
                f"{bold(project_name)}\n"
                f"{old_draft} → {new_draft}"
            )
            changes.append(f"draft increased {old_draft}->{new_draft}: {project_name}")

    if DEBUG:
        logger.debug(
            "Project comparison results: %s",
            json.dumps({"alerts": len(alerts), "changes": changes}, indent=2),
        )

    return alerts, changes


def check_once():
    snapshot = load_snapshot()

    try:
        current_projects = fetch_projects()
    except AuthenticationExpiredError as exc:
        logger.error("%s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc, emergency=True)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return
    except requests.RequestException as exc:
        logger.exception("Dreamliner API request failed; will retry on next poll: %s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc, emergency=True)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return
    except Exception as exc:
        logger.exception("Check failed; will retry on next poll: %s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return

    record_api_success(current_projects)
    previous_projects = snapshot.get("projects", [])
    if previous_projects and snapshot.get("snapshot_version") != SNAPSHOT_VERSION:
        logger.info("Old browser snapshot detected; saving API baseline before change alerts")
        previous_projects = []

    auth_warning_sent_on = snapshot.get("auth_warning_sent_on")
    health_check_sent_at = snapshot.get("health_check_sent_at")
    emergency_auth_sent_at = snapshot.get("emergency_auth_sent_at")
    token_expiry_epoch = snapshot.get("token_expiry_epoch")
    token_expiry_warnings_sent = snapshot.get("token_expiry_warnings_sent") or []
    alerts = []
    changes = []

    if previous_projects:
        change_alerts, detected_changes = compare_projects(previous_projects, current_projects)
        alerts.extend(change_alerts)
        changes.extend(detected_changes)
    else:
        logger.info("Baseline snapshot will be saved; change alerts start after baseline")

    logger.info("Changes detected: %s", len(changes))
    for change in changes:
        logger.info("Change: %s", change)

    sent_count = 0
    for alert in alerts:
        if try_send_telegram(alert, "regular alert"):
            sent_count += 1

    logger.info("Telegram messages sent: %s", sent_count)
    save_snapshot(
        current_projects,
        snapshot.get("daily_summary_sent_on"),
        auth_warning_sent_on,
        health_check_sent_at,
        emergency_auth_sent_at,
        token_expiry_epoch,
        token_expiry_warnings_sent,
    )


def startup_auth_test():
    logger.info("Running startup authentication test")
    snapshot = load_snapshot()

    try:
        projects = fetch_projects()
    except AuthenticationExpiredError as exc:
        logger.error("Startup authentication test failed: %s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc, emergency=True)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return False
    except requests.RequestException as exc:
        logger.exception("Startup authentication test failed: %s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc, emergency=True)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return False
    except Exception as exc:
        logger.exception("Startup authentication test failed: %s", exc)
        emergency_auth_sent_at = record_api_failure(snapshot, exc)
        save_snapshot(
            snapshot.get("projects", []),
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            snapshot.get("health_check_sent_at"),
            emergency_auth_sent_at,
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )
        return False

    record_api_success(projects)
    logger.info("Startup authentication test passed. Projects detected: %s", len(projects))

    snapshot_projects = snapshot.get("projects") or projects
    if snapshot.get("snapshot_version") != SNAPSHOT_VERSION:
        snapshot_projects = projects

    health_check_sent_at = snapshot.get("health_check_sent_at") or iso_now()
    if (
        not snapshot.get("projects")
        or snapshot.get("snapshot_version") != SNAPSHOT_VERSION
        or not snapshot.get("health_check_sent_at")
    ):
        save_snapshot(
            snapshot_projects,
            snapshot.get("daily_summary_sent_on"),
            snapshot.get("auth_warning_sent_on"),
            health_check_sent_at,
            snapshot.get("emergency_auth_sent_at"),
            snapshot.get("token_expiry_epoch"),
            snapshot.get("token_expiry_warnings_sent"),
        )

    return True


def log_shutdown():
    logger.info("Shutdown time: %s", now_label())
    logger.info(
        "Last successful API poll: %s",
        RUNTIME_STATE["last_successful_api_poll"] or "Never",
    )
    logger.info("Projects tracked: %s", RUNTIME_STATE["projects_tracked"])


def monitor():
    logger.info("Monitoring Dreamliner API every %s seconds", CHECK_INTERVAL_SECONDS)
    startup_auth_test()
    while True:
        try:
            check_once()
        except Exception as exc:
            logger.exception("Unexpected monitor error; retrying after sleep: %s", exc)
        time.sleep(CHECK_INTERVAL_SECONDS)


def main():
    configure_logging()
    atexit.register(log_shutdown)

    parser = argparse.ArgumentParser(description="Dreamliner API Telegram alert bot")
    parser.add_argument("command", choices=["check", "monitor"])
    args = parser.parse_args()

    if args.command == "check":
        check_once()
    elif args.command == "monitor":
        monitor()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Stopped by user")
        sys.exit(0)
