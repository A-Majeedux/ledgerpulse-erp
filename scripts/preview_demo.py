"""Run the app for a demo, inside a frame, on a machine nobody logs into.

**This is a preview tool, not a deployment.** Two things are relaxed, and only
here, because a demo page is shown inside another site's iframe:

  * the session cookie is readable as a third-party cookie (SameSite=None), and
  * the CSRF check is switched off, because a browser that blocks third-party
    cookies loses the session and therefore the token with it.

Everything else is untouched: passwords, permissions, organization scoping and
the audit trail all still apply.

The first run on an empty database also builds the demo company (see
`scripts/seed_demo.py`) so the screens have something real to show:

    DATABASE_URL=postgresql://postgres:@/zyro_demo?host=/tmp/pgdata \\
        python scripts/preview_demo.py

    PORT=8000        the port to listen on (8000 by default)
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("DATABASE_URL", "postgresql://postgres:@/zyro_demo?host=/tmp/pgdata")
os.environ.setdefault("SECRET_KEY", "demo-preview-key")
os.environ.setdefault("FLASK_ENV", "development")

import auth.services as auth_services

auth_services.validate_csrf = lambda: None

import app as flask_app

DEMO_COMPANY = "Noor Agri Traders (Pvt) Ltd"


def demo_company_missing():
    from core.db import get_conn
    conn = get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) FROM organizations WHERE name = %s", (DEMO_COMPANY,))
        return cursor.fetchone()[0] == 0
    finally:
        cursor.close()
        conn.close()


def main():
    if demo_company_missing():
        print("The demo company is not there yet - building it first.")
        sys.path.insert(0, HERE)
        import seed_demo
        seed_demo.main()

    flask_app.app.config.update(SESSION_COOKIE_SAMESITE="None", SESSION_COOKIE_SECURE=False)
    port = int(os.environ.get("PORT", "8000"))
    print("Serving the demo on http://0.0.0.0:%d" % port)
    flask_app.app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
