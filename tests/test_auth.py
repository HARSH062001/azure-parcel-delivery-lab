import tempfile
import os
import time
import unittest
from unittest.mock import patch

from app.main import create_app


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-only-session-key",
            "TENANT_ID": "test-tenant", "CLIENT_ID": "test-client",
            "CLIENT_SECRET": "test-only-credential", "SESSION_DIRECTORY": self.temp.name,
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def callback(self, claims):
        with self.client.session_transaction() as s:
            s["auth_flow"] = {"state": "test-state"}
        with patch("app.main.msal.ConfidentialClientApplication") as factory:
            factory.return_value.acquire_token_by_auth_code_flow.return_value = {"id_token_claims": claims}
            return self.client.get("/auth/callback?state=test-state&code=test-only")

    def claims(self, **overrides):
        result = {"tid": "test-tenant", "aud": "test-client", "oid": "test-driver",
                  "name": "Parcel Riley", "exp": time.time() + 3600, "roles": ["Driver"]}
        result.update(overrides)
        return result

    def test_callback_without_flow_is_rejected(self):
        self.assertEqual(self.client.get("/auth/callback?code=untrusted").status_code, 400)

    def test_hosted_settings_require_https_and_managed_identity(self):
        hostname = "parcel-example.azurewebsites.net"
        config = {"TESTING": True, "SECRET_KEY": "test-only", "HOSTED": True,
                  "SESSION_DIRECTORY": self.temp.name,
                  "STORAGE_AUTH_MODE": "managed_identity",
                  "REDIRECT_URI": f"https://{hostname}/auth/callback"}
        with patch.dict(os.environ, {"WEBSITE_HOSTNAME": hostname}):
            hosted_app = create_app(config)
            response = hosted_app.test_client().get("/", base_url=f"https://{hostname}")
            self.assertIn("Secure", response.headers.get("Set-Cookie", ""))
            for invalid in ({"REDIRECT_URI": "http://localhost:5000/auth/callback"},
                            {"REDIRECT_URI": "https://other.example/auth/callback"},
                            {"STORAGE_AUTH_MODE": "cli"}):
                with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                    create_app({**config, **invalid})

    def test_provider_error_exposes_only_category_and_numeric_code(self):
        with self.client.session_transaction() as s:
            s["auth_flow"] = {"state": "expected"}
        with patch("app.main.msal.ConfidentialClientApplication") as factory:
            factory.return_value.acquire_token_by_auth_code_flow.return_value = {
                "error": "invalid_client",
                "error_description": "AADSTS7000215: submitted credential DO-NOT-DISPLAY",
                "access_token": "PRIVATE-TOKEN",
            }
            response = self.client.get("/auth/callback?code=PRIVATE-CODE", follow_redirects=True)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.request.path, "/auth/error")
        self.assertIn(b"invalid_client / AADSTS7000215", response.data)
        for private in (b"DO-NOT-DISPLAY", b"PRIVATE-TOKEN", b"PRIVATE-CODE"):
            self.assertNotIn(private, response.data)
        with self.client.session_transaction() as s:
            self.assertNotIn("user", s)

    def test_library_state_failure_does_not_create_session(self):
        with self.client.session_transaction() as s:
            s["auth_flow"] = {"state": "expected"}
        with patch("app.main.msal.ConfidentialClientApplication") as factory:
            factory.return_value.acquire_token_by_auth_code_flow.side_effect = ValueError("state mismatch")
            self.assertEqual(self.client.get("/auth/callback?state=wrong").status_code, 400)
        with self.client.session_transaction() as s:
            self.assertNotIn("user", s)

    def test_tenant_audience_expiry_and_role_boundaries(self):
        for changes in ({"tid": "other"}, {"aud": "other"}, {"exp": 1}, {"roles": []}, {"oid": ""}):
            with self.subTest(changes=changes):
                self.assertEqual(self.callback(self.claims(**changes)).status_code, 403)
                with self.client.session_transaction() as s:
                    self.assertNotIn("user", s)

    def test_each_supported_role_can_sign_in(self):
        for role in ("Dispatcher", "Driver", "Support"):
            with self.subTest(role=role):
                response = self.callback(self.claims(roles=[role]))
                self.assertEqual(response.status_code, 302)
                page = self.client.get("/")
                self.assertIn(role.encode(), page.data)
                self.assertNotIn(b"test-only-credential", page.data)
                self.assertIn("HttpOnly", page.headers.get("Set-Cookie", ""))

    def test_expired_local_session_is_removed(self):
        with self.client.session_transaction() as s:
            s["user"] = {"expires": 1, "name": "Old", "roles": ["Driver"]}
        self.assertIn(b"Sign in with Microsoft", self.client.get("/").data)

    def test_logout_requires_csrf_and_clears_local_session(self):
        self.callback(self.claims())
        self.assertEqual(self.client.post("/logout", data={"csrf": "wrong"}).status_code, 400)
        with self.client.session_transaction() as s:
            csrf = s["csrf"]
        self.assertEqual(self.client.post("/logout", data={"csrf": csrf}).status_code, 302)
        self.assertIn(b"Sign in with Microsoft", self.client.get("/").data)


if __name__ == "__main__":
    unittest.main()
