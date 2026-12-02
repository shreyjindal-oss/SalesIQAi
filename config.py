"""Environment configuration (read once at import)."""
import os


def _int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


CONFIG = {
    "CRAWL_TOKEN": os.environ.get("CRAWL_TOKEN", ""),
    "ROSTER_SHEET_URL": os.environ.get("ROSTER_SHEET_URL", ""),
    "GNEWS_API_KEY": os.environ.get("GNEWS_API_KEY", ""),
    "SENDGRID_API_KEY": os.environ.get("SENDGRID_API_KEY", ""),
    "EMAIL_FROM": os.environ.get("EMAIL_FROM", "alerts@thesqua.re"),
    "EMAIL_TO": os.environ.get("EMAIL_TO", ""),
    "EMAIL_MODE": os.environ.get("EMAIL_MODE", "changes-only"),
    "DETAIL_CAP": _int("DETAIL_CAP", 40),
    "DASHBOARD_URL": os.environ.get("DASHBOARD_URL", ""),
    # optional: Companies House key turns on the registered-office "office move" check
    "COMPANIES_HOUSE_API_KEY": os.environ.get("COMPANIES_HOUSE_API_KEY", ""),
    "CH_BATCH": _int("CH_BATCH", 50),   # accounts checked per crawl
    # New leads about a Salesforce account go to the account owner, who gets an email ("off" to stop)
    "AUTO_ASSIGN": os.environ.get("AUTO_ASSIGN", "on"),
    "AUTO_ASSIGN_EMAIL_MAX": _int("AUTO_ASSIGN_EMAIL_MAX", 20),
    # Cloud Scheduler calls /tasks/crawl with a Google-signed OIDC token from this
    # service account, for this audience (the service URL). Set by deploy/setup_gcp.sh.
    "SCHEDULER_SA_EMAIL": os.environ.get("SCHEDULER_SA_EMAIL", ""),
    "OIDC_AUDIENCE": os.environ.get("OIDC_AUDIENCE", ""),
}
