"""Local Entra-authenticated parcel application."""
import os
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID
from urllib.parse import urlsplit

import msal
from cachelib.file import FileSystemCache
from dotenv import load_dotenv
from flask import Flask, abort, redirect, render_template, request, session, url_for
from flask_session import Session

ROOT = Path(__file__).resolve().parents[1]
ROLES = {"Dispatcher", "Driver", "Support"}


def create_app(test_config=None):
    hosted = bool(os.getenv("WEBSITE_HOSTNAME"))
    if not hosted:
        load_dotenv(ROOT / ".env")
    app = Flask(__name__)
    app.config.update(
        TENANT_ID=os.getenv("TENANT_ID", ""),
        CLIENT_ID=os.getenv("CLIENT_ID", ""),
        CLIENT_SECRET=os.getenv("CLIENT_SECRET", ""),
        SECRET_KEY=os.getenv("SESSION_SECRET", ""),
        STORAGE_ACCOUNT_NAME=os.getenv("STORAGE_ACCOUNT_NAME", ""),
        STORAGE_AUTH_MODE=os.getenv("STORAGE_AUTH_MODE", "cli"),
        PHOTO_JOBS_ENABLED=os.getenv("PHOTO_JOBS_ENABLED", "false").lower() == "true",
        RILEY_OBJECT_ID=os.getenv("RILEY_OBJECT_ID", ""),
        ALEX_OBJECT_ID=os.getenv("ALEX_OBJECT_ID", ""),
        MAX_CONTENT_LENGTH=6 * 1024 * 1024,
        HOSTED=hosted,
        REDIRECT_URI=os.getenv("REDIRECT_URI", "http://localhost:5000/auth/callback"),
        SESSION_DIRECTORY=os.getenv("SESSION_DIRECTORY", "/home/data/parcel-sessions" if hosted else str(ROOT / ".local" / "sessions")),
        SESSION_TYPE="cachelib",
        SESSION_COOKIE_NAME="parcel_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=hosted,
        SESSION_PERMANENT=True,
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    )
    if test_config:
        app.config.update(test_config)
    if app.config["HOSTED"]:
        callback_url = urlsplit(app.config["REDIRECT_URI"])
        if (callback_url.scheme != "https" or not callback_url.hostname
                or callback_url.netloc != os.getenv("WEBSITE_HOSTNAME")
                or callback_url.path != "/auth/callback"
                or callback_url.query or callback_url.fragment):
            raise RuntimeError("Set REDIRECT_URI to the app's exact HTTPS callback URL.")
        if app.config["STORAGE_AUTH_MODE"] != "managed_identity":
            raise RuntimeError("Hosted storage must use managed_identity.")
        app.config["SESSION_COOKIE_SECURE"] = True
    if not app.config.get("TESTING"):
        for key in ("TENANT_ID", "CLIENT_ID"):
            try:
                UUID(app.config[key])
            except (ValueError, TypeError, AttributeError):
                raise RuntimeError(f"Configure a valid {key} in application settings.") from None
        for key in ("CLIENT_SECRET", "SECRET_KEY"):
            if not app.config[key] or app.config[key].startswith("PASTE_"):
                raise RuntimeError(f"Configure {key} in application settings.")
    cache_dir = Path(app.config.get("SESSION_DIRECTORY", ROOT / ".local" / "sessions"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    app.config["SESSION_CACHELIB"] = FileSystemCache(str(cache_dir), threshold=1000, mode=0o600)
    Session(app)
    from .parcels import bp
    app.register_blueprint(bp)

    def identity_client():
        return msal.ConfidentialClientApplication(
            app.config["CLIENT_ID"],
            authority=f"https://login.microsoftonline.com/{app.config['TENANT_ID']}",
            client_credential=app.config["CLIENT_SECRET"],
            timeout=20,
        )

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/")
    def home():
        user = session.get("user")
        if user and user["expires"] <= time.time():
            session.clear()
            user = None
        session.setdefault("csrf", secrets.token_urlsafe(32))
        return render_template("index.html", user=user, csrf=session["csrf"])

    @app.get("/login")
    def login():
        session.clear()
        app.session_interface.regenerate(session)
        try:
            flow = identity_client().initiate_auth_code_flow(
                scopes=[], redirect_uri=app.config["REDIRECT_URI"], prompt="select_account"
            )
        except (ValueError, RuntimeError):
            return "Could not start sign-in. Check the local configuration.", 503
        if "auth_uri" not in flow:
            return "Could not start sign-in.", 503
        session["auth_flow"] = flow
        return redirect(flow["auth_uri"])

    @app.get("/auth/callback")
    def callback():
        flow = session.pop("auth_flow", None)
        if not flow:
            return "Sign-in session missing or expired. Start again from the home page.", 400
        try:
            result = identity_client().acquire_token_by_auth_code_flow(flow, request.args)
        except ValueError:
            session.clear()
            return "Sign-in response validation failed. Start again.", 400
        claims = result.get("id_token_claims") or {}
        if not claims:
            session.clear()
            allowed_errors = {
                "invalid_client", "invalid_grant", "invalid_scope", "unauthorized_client",
                "access_denied", "interaction_required", "consent_required",
                "server_error", "temporarily_unavailable",
            }
            category = result.get("error")
            if category not in allowed_errors:
                category = "token_response_missing_identity"
            # Descriptions can contain submitted credentials. Extract only a numeric
            # AADSTS identifier; never render or log the raw token response.
            match = re.search(r"\bAADSTS([0-9]{3,12})\b", str(result.get("error_description", "")))
            session["auth_error"] = category + (f" / AADSTS{match.group(1)}" if match else "")
            # Remove the authorization code from the address bar.
            return redirect(url_for("auth_error"))
        if (claims.get("tid") != app.config["TENANT_ID"]
                or claims.get("aud") != app.config["CLIENT_ID"]
                or not claims.get("oid")
                or claims.get("exp", 0) <= time.time()):
            session.clear()
            abort(403)
        roles = sorted(ROLES.intersection(claims.get("roles", [])))
        if not roles:
            session.clear()
            return "No recognized parcel app role assigned. Contact the lab administrator.", 403
        session.clear()
        # Rotate the server-side session ID after authentication.
        session["csrf"] = secrets.token_urlsafe(32)
        app.session_interface.regenerate(session)
        session["user"] = {
            "name": claims.get("name", "Parcel user"),
            "oid": claims["oid"],
            "roles": roles,
            "expires": min(claims["exp"], time.time() + 1800),
        }
        # Tokens and the client secret are never rendered or stored in browser cookies.
        return redirect(url_for("home"))

    @app.get("/auth/error")
    def auth_error():
        diagnostic = session.pop("auth_error", "No diagnostic available. Start a new sign-in.")
        return render_template("auth_error.html", diagnostic=diagnostic), 401

    @app.post("/logout")
    def logout():
        if not secrets.compare_digest(str(session.get("csrf", "")), str(request.form.get("csrf", ""))) or not session.get("csrf"):
            abort(400)
        session.clear()
        return redirect(url_for("home"))

    return app
