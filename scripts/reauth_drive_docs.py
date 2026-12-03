"""Re-consent the shared Drive token with the Google Docs scope added.

The enrich stage structures each meeting's transcript Google Doc (one heading per
agenda item) so summaries can deep-link into the transcript. That needs the
``documents`` scope, which the existing ``DRIVE_TOKEN_FILE`` (drive + drive.file)
doesn't have — and a cached token is only re-consented when it's missing. This
script removes the cached token and runs the one-time browser consent for the
**superset** of scopes, so both the transcript uploader (drive/drive.file) and the
enrich stage (documents) keep working from one token.

Prerequisite: enable the **Google Docs API** in the OAuth client's Cloud project
first, or the enrich stage's Docs calls 403 even with the scope granted.

Run it yourself (opens a browser); stop the worker first so it isn't mid-upload:

    python scripts/reauth_drive_docs.py
"""

from __future__ import annotations

import os

from src.processors.helpers.google_auth import load_credentials
from src.processors.upload_transcript import DESKTOP_APP_CLIENT_SECRET, DRIVE_TOKEN_FILE

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/documents",
]


def main() -> None:
    print("Re-consenting the Drive token WITH the Google Docs scope.")
    print(f"  client secret: {DESKTOP_APP_CLIENT_SECRET}")
    print(f"  token file:    {DRIVE_TOKEN_FILE}")
    if os.path.exists(DRIVE_TOKEN_FILE):
        backup = DRIVE_TOKEN_FILE + ".bak"
        os.replace(DRIVE_TOKEN_FILE, backup)
        print(f"  existing token moved to {backup} (restore it if consent is aborted)")

    creds = load_credentials(
        scopes=SCOPES,
        client_secret_path=DESKTOP_APP_CLIENT_SECRET,
        token_path=DRIVE_TOKEN_FILE,
    )
    granted = set(creds.scopes or [])
    print("Granted scopes:")
    for scope in SCOPES:
        print(f"  [{'x' if scope in granted else ' '}] {scope}")
    if "https://www.googleapis.com/auth/documents" not in granted:
        raise SystemExit(
            "documents scope was NOT granted — re-run and approve all permissions."
        )
    print("Done. The enrich stage can now structure transcript Docs.")


if __name__ == "__main__":
    main()
