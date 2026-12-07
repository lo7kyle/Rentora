"""Notification & Application-Tracking Alert Service.

Handles two primary alert workflows requested by Kyle & Cindy:
1. `NEW_MATCH`: Fires when a newly discovered listing passes all hard filters
   (Toto 22 lbs, >=2bd/2ba, <=$4,800/mo) and meets `MIN_ALERT_SCORE`.
2. `APPLIED_PRICE_CHANGE` / `APPLIED_MATCH_REMINDER`: Fires when a refresh pull or
   bookmarklet capture matches a listing you have ALREADY applied to
   (`application_status == APPLIED`), or when an applied listing receives a price
   drop or cross-platform update, ensuring you never lose track of active applications.

Alerts are always persisted to SQLite (`NotificationLog`) for the Web Dashboard
and dispatched via SMTP email (e.g. Gmail App Password to `lo7kyle@gmail.com`)
whenever SMTP credentials are configured.
"""

from datetime import datetime, timezone
from email.message import EmailMessage
import logging
import smtplib
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import NotificationLog, SilverListing
from app.schemas import ApplicationStatus

logger = logging.getLogger(__name__)


def send_email_alert(
    subject: str,
    body_text: str,
    settings: Optional[Settings] = None,
) -> bool:
    """Send a plain-text alert email via STARTTLS SMTP. Returns True if sent."""
    cfg = settings or get_settings()
    recipients = cfg.recipient_list
    if not recipients or not cfg.smtp_user or not cfg.smtp_password:
        logger.info(
            "SMTP not configured (smtp_user/smtp_password missing); "
            "alert logged to dashboard only: %s",
            subject,
        )
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.smtp_from or cfg.smtp_user
    msg["To"] = ", ".join(recipients)
    msg.set_content(body_text)

    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.login(cfg.smtp_user, cfg.smtp_password)
            server.send_message(msg)
        logger.info("Sent Rentora email alert '%s' to %s", subject, recipients)
        return True
    except Exception as exc:
        logger.warning("Failed to send SMTP email alert '%s': %s", subject, exc)
        return False


def _create_notification(
    db: Session,
    listing: SilverListing,
    alert_type: str,
    title: str,
    message: str,
    settings: Settings,
    send_email: bool = True,
) -> NotificationLog:
    """Persist a NotificationLog row and optionally send an email."""
    email_sent = False
    if send_email:
        email_body = (
            f"{title}\n"
            f"{'=' * len(title)}\n\n"
            f"{message}\n\n"
            f"Address: {listing.address or 'N/A'}, {listing.city or 'South Bay'} {listing.zip_code or ''}\n"
            f"Rent: ${listing.price_monthly:,.0f}/mo | Layout: {listing.bedrooms}bd/{listing.bathrooms:g}ba\n"
            f"Score: {listing.score} | Application Status: {listing.application_status}\n"
            f"Summary: {listing.llm_summary}\n"
        )
        email_sent = send_email_alert(f"[Rentora] {title}", email_body, settings=settings)

    row = NotificationLog(
        listing_id=listing.id,
        alert_type=alert_type,
        title=title,
        message=message,
        email_sent=email_sent,
        is_read=False,
    )
    db.add(row)
    listing.last_alerted_at = datetime.now(timezone.utc)
    return row


def evaluate_listing_notifications(
    db: Session,
    listing: SilverListing,
    is_new: bool,
    is_duplicate_merge: bool,
    price_changed: bool,
    previous_price: Optional[float],
    settings: Optional[Settings] = None,
) -> list[str]:
    """Evaluate whether a listing insert/update warrants dashboard + email alerts.

    Returns a list of human-readable alert summaries triggered in this step.
    """
    cfg = settings or get_settings()
    triggered: list[str] = []

    # Case 1: Tracking a listing we ALREADY have an active application for
    is_applied_or_active = listing.application_status in {
        ApplicationStatus.APPLIED.value,
        ApplicationStatus.WAITLISTED.value,
        ApplicationStatus.TOURED.value,
    }
    if is_applied_or_active and is_duplicate_merge:
        if price_changed and previous_price is not None:
            delta = listing.price_monthly - previous_price
            direction = "dropped" if delta < 0 else "changed"
            title = f"Applied Listing Price {direction.title()}: {listing.title}"
            msg = (
                f"A listing you already marked '{listing.application_status}' {direction} "
                f"from ${previous_price:,.0f}/mo to ${listing.price_monthly:,.0f}/mo."
            )
            _create_notification(
                db,
                listing,
                alert_type="APPLIED_PRICE_CHANGE",
                title=title,
                message=msg,
                settings=cfg,
            )
            triggered.append(title)
        elif listing.is_eligible:
            title = f"Applied Match Tracked Again: {listing.title}"
            msg = (
                f"Seen again during refresh/ingest — you already have status "
                f"'{listing.application_status}' on this matching listing "
                f"(Score {listing.score}, ${listing.price_monthly:,.0f}/mo)."
            )
            _create_notification(
                db,
                listing,
                alert_type="APPLIED_MATCH_REMINDER",
                title=title,
                message=msg,
                settings=cfg,
            )
            triggered.append(title)

    # Case 2: Brand-new listing matching criteria and exceeding score threshold
    if is_new and listing.is_eligible and listing.score >= cfg.min_alert_score:
        title = f"New Match (Score {listing.score}): {listing.title}"
        msg = (
            f"New eligible South Bay listing for Kyle, Cindy & Toto: "
            f"${listing.price_monthly:,.0f}/mo, {listing.bedrooms}bd/{listing.bathrooms:g}ba "
            f"in {listing.city or 'South Bay'}."
        )
        _create_notification(
            db,
            listing,
            alert_type="NEW_MATCH",
            title=title,
            message=msg,
            settings=cfg,
        )
        triggered.append(title)

    return triggered


def send_applied_tracking_digest(
    db: Session,
    settings: Optional[Settings] = None,
) -> Tuple[int, bool]:
    """Build and optionally email a summary of all eligible listings with active applications."""
    cfg = settings or get_settings()
    applied_rows = (
        db.query(SilverListing)
        .filter(
            SilverListing.application_status.in_(
                [
                    ApplicationStatus.APPLIED.value,
                    ApplicationStatus.WAITLISTED.value,
                ]
            ),
            SilverListing.is_eligible.is_(True),
        )
        .order_by(SilverListing.score.desc())
        .all()
    )

    if not applied_rows:
        return 0, False

    lines = [
        "Rentora — Active Matching Applications Summary",
        "==============================================",
        "",
    ]
    for row in applied_rows:
        lines.append(
            f"- [{row.application_status}] {row.title} | ${row.price_monthly:,.0f}/mo | "
            f"Score {row.score} | Applied: {row.applied_at.date() if row.applied_at else 'N/A'}"
        )
        if row.user_notes:
            lines.append(f"  Notes: {row.user_notes}")

    sent = send_email_alert(
        subject=f"[Rentora] Tracking {len(applied_rows)} Matching Applied Listing(s)",
        body_text="\n".join(lines),
        settings=cfg,
    )
    return len(applied_rows), sent
