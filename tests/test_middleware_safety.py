"""The middleware must protect secrets and must never change or break the project's responses."""
import json
from unittest import mock

from django.test import Client, override_settings
from rest_framework_simplejwt.tokens import RefreshToken

from drf_user_activity_tracker_mongodb import ACTIVITY_TRACKER_SIGNAL
from drf_user_activity_tracker_mongodb.middleware import activity_tracker_middleware as middleware
from drf_user_activity_tracker_mongodb.utils import MASK
from tests.base import MongoTestCase, User, drain_log_queue


class CredentialMaskingTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("alice", password="pw")

    def test_credentials_in_headers_are_masked_but_names_kept(self):
        self.client.cookies["sessionid"] = "session-secret"
        self.client.cookies["csrftoken"] = "csrf-secret"
        self.client.get("/ping/", HTTP_X_API_KEY="key-secret", HTTP_USER_AGENT="agent/1.0", **self.auth_header(self.user))

        [log] = drain_log_queue()
        headers = log["headers"]
        self.assertEqual(headers["AUTHORIZATION"], f"Bearer {MASK}")
        self.assertIn(f"sessionid={MASK}", headers["COOKIE"])
        self.assertIn(f"csrftoken={MASK}", headers["COOKIE"])
        self.assertEqual(headers["X_API_KEY"], MASK)
        self.assertEqual(headers["USER_AGENT"], "agent/1.0")
        self.assertNotIn("secret", json.dumps(headers))

    def test_secrets_in_body_are_masked(self):
        body = [{"new_password": "a", "Password2": "b", "token": "c", "api_key": "d", "card_number": "e",
                 "cvv": "f", "otp": "g", "username": "alice", "nested": [[{"client_secret": "h"}]]}]
        self.client.post("/echo/", data=json.dumps(body), content_type="application/json", **self.auth_header(self.user))

        [log] = drain_log_queue()
        [item] = log["body"]
        self.assertEqual(item["username"], "alice")
        for key in ("new_password", "Password2", "token", "api_key", "card_number", "cvv", "otp"):
            self.assertEqual(item[key], MASK, key)
        self.assertEqual(item["nested"][0][0]["client_secret"], MASK)

    def test_query_string_is_kept_as_is(self):
        self.client.get("/ping/?page=2&token=abc", **self.auth_header(self.user))
        [log] = drain_log_queue()
        self.assertEqual(log["api"], "http://testserver/ping/?page=2&token=abc")

    def test_refresh_token_does_not_identify_a_user(self):
        refresh = RefreshToken.for_user(self.user)
        self.client.get("/ping/", HTTP_AUTHORIZATION=f"Bearer {refresh}")
        self.assertEqual(drain_log_queue(), [])


class ClientIpTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("alice", password="pw")

    def test_direct_client_cannot_forge_its_ip(self):
        self.client.get("/ping/", HTTP_X_FORWARDED_FOR="81.2.69.160", REMOTE_ADDR="8.8.8.8",
                        **self.auth_header(self.user))
        [log] = drain_log_queue()
        self.assertEqual(log["client_ip_address"], "8.8.8.8")
        self.assertEqual(log["country"], "United States")
        self.assertEqual(log["headers"]["X_FORWARDED_FOR"], "81.2.69.160")

    def test_client_behind_a_proxy(self):
        # The client forged the first value; the proxy (10.0.0.2) appended the real client address.
        self.client.get("/ping/", HTTP_X_FORWARDED_FOR="81.2.69.160, 8.8.8.8", REMOTE_ADDR="10.0.0.2",
                        **self.auth_header(self.user))
        [log] = drain_log_queue()
        self.assertEqual(log["client_ip_address"], "8.8.8.8")
        self.assertEqual(log["country"], "United States")


class FailOpenTests(MongoTestCase):
    """Whatever goes wrong while logging, the project's response is returned unchanged."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("alice", password="pw")

    def test_invalid_json_response_is_returned_and_logged(self):
        response = self.client.get("/not-json/", **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"not json")
        [log] = drain_log_queue()
        self.assertEqual(log["response"], middleware.INVALID_JSON)

    def test_unexpected_logging_error_does_not_break_the_request(self):
        with mock.patch.object(middleware, "get_headers", side_effect=RuntimeError("boom")), \
                self.assertLogs("error", "ERROR") as logs:
            response = self.client.get("/ping/", **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertIn("RuntimeError", logs.output[0])
        self.assertEqual(drain_log_queue(), [])

    def test_failing_signal_listener_does_not_break_the_request_or_other_listeners(self):
        received = []

        def broken(**kwargs):
            raise RuntimeError("listener bug")

        def working(**kwargs):
            received.append(kwargs["url_name"])

        for listener in (broken, working):
            ACTIVITY_TRACKER_SIGNAL.listen += listener
            self.addCleanup(ACTIVITY_TRACKER_SIGNAL.listen.__isub__, listener)

        with override_settings(DRF_ACTIVITY_TRACKER_SIGNAL=True), self.assertLogs("error", "ERROR"):
            response = Client().get("/ping/", **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(received, ["ping"])

    @override_settings(DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE=10)
    def test_large_bodies_are_not_parsed(self):
        response = Client().post("/echo/", data=json.dumps({"data": "x" * 100}), content_type="application/json",
                                 **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        [log] = drain_log_queue()
        self.assertRegex(log["body"], r"^\*\* Too large to log \(\d+ bytes\) \*\*$")
        self.assertRegex(log["response"], r"^\*\* Too large to log \(\d+ bytes\) \*\*$")

    def test_app_mounted_under_a_prefix(self):
        # request.path includes SCRIPT_NAME; URL resolution must use path_info or every request 404s.
        response = self.client.get("/ping/", SCRIPT_NAME="/api", **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        [log] = drain_log_queue()
        self.assertEqual(log["url_name"], "ping")
        self.assertEqual(log["url_path"], "/api/ping/")

    def test_unknown_url_is_left_to_django(self):
        response = self.client.get("/does-not-exist/", **self.auth_header(self.user))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(drain_log_queue(), [])
