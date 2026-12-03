"""Fallback stubs for Google OAuth C-extensions when running unit tests outside the target venv."""

import sys
import types


def ensure_google_stubs():
    try:
        from google.oauth2.credentials import Credentials  # noqa: F401
        return
    except Exception:
        pass

    for mod_name in [
        "google",
        "google.oauth2",
        "google.oauth2.credentials",
        "google.auth",
        "google.auth.transport",
        "google.auth.transport.requests",
        "google.auth.exceptions",
        "google_auth_oauthlib",
        "google_auth_oauthlib.flow",
        "googleapiclient",
        "googleapiclient.discovery",
    ]:
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)

    sys.modules["google.oauth2.credentials"].Credentials = object
    sys.modules["google.auth.transport.requests"].Request = object
    sys.modules["google.auth.exceptions"].RefreshError = Exception
    sys.modules["google_auth_oauthlib.flow"].InstalledAppFlow = object
    sys.modules["googleapiclient.discovery"].build = lambda *a, **kw: None
