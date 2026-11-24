import json

from django.test import Client, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from drf_user_activity_tracker_mongodb import ACTIVITY_TRACKER_SIGNAL
from drf_user_activity_tracker_mongodb.start_logger_when_server_starts import LOGGER_THREAD
from tests.base import MongoTestCase, User, drain_log_queue


class ActivityTrackerMiddlewareTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("alice", password="pw")

    def test_logs_authenticated_json_request(self):
        response = self.client.get("/ping/?a=1", **self.auth_header(self.user))

        self.assertEqual(response.status_code, 200)
        [log] = drain_log_queue()
        self.assertEqual(log["url_name"], "ping")
        self.assertEqual(log["url_path"], "/ping/")
        self.assertEqual(log["api"], "http://testserver/ping/?a=1")
        self.assertEqual(log["method"], "GET")
        self.assertEqual(log["user_id"], self.user.id)
        self.assertEqual(log["status_code"], 200)
        self.assertEqual(log["response"], {"ok": True})
        self.assertEqual(log["client_ip_address"], "127.0.0.1")
        self.assertIsNotNone(log["created_time"].tzinfo)

    def test_string_user_id_claim_is_stored_as_int(self):
        # simplejwt >= 5.5.1 always writes the user id claim as a string.
        token = AccessToken.for_user(self.user)
        token["user_id"] = str(self.user.id)

        self.client.get("/ping/", HTTP_AUTHORIZATION=f"Bearer {token}")

        [log] = drain_log_queue()
        self.assertEqual(log["user_id"], self.user.id)
        self.assertIsInstance(log["user_id"], int)

    def test_path_types(self):
        expected = {
            "ABSOLUTE": "http://example.com/ping/?a=1",
            "FULL_PATH": "/ping/?a=1",
            # get_raw_uri() was removed from Django 4.0; the package must not depend on it.
            "RAW_URI": "http://example.com/ping/?a=1",
        }
        for path_type, api in expected.items():
            with self.subTest(path_type=path_type), override_settings(DRF_ACTIVITY_TRACKER_PATH_TYPE=path_type):
                # A new Client builds a new middleware chain, which reads the overridden setting.
                response = Client().get("/ping/?a=1", HTTP_HOST="example.com", **self.auth_header(self.user))
                self.assertEqual(response.status_code, 200)
                [log] = drain_log_queue()
                self.assertEqual(log["api"], api)

    def test_masks_sensitive_data(self):
        body = {"username": "alice", "password": "secret", "nested": {"refresh": "r"}, "items": [{"access": "a"}]}
        self.client.post("/echo/", data=json.dumps(body), content_type="application/json",
                         **self.auth_header(self.user))

        [log] = drain_log_queue()
        self.assertEqual(log["body"]["username"], "alice")
        self.assertEqual(log["body"]["password"], "***FILTERED***")
        self.assertEqual(log["body"]["nested"]["refresh"], "***FILTERED***")
        self.assertEqual(log["body"]["items"][0]["access"], "***FILTERED***")
        self.assertEqual(log["response"]["access"], "***FILTERED***")

    def test_anonymous_requests_are_skipped(self):
        self.client.get("/ping/")
        self.assertEqual(drain_log_queue(), [])

    def test_invalid_token_is_skipped(self):
        response = self.client.get("/ping/", HTTP_AUTHORIZATION="Bearer not-a-jwt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(drain_log_queue(), [])

    def test_dont_skip_url_name_logs_anonymous_requests(self):
        with override_settings(DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME=["public"]):
            Client().get("/public/")
        [log] = drain_log_queue()
        self.assertEqual(log["url_name"], "public")
        self.assertIsNone(log["user_id"])

    def test_access_token_in_response_identifies_user(self):
        token = self.auth_header(self.user)["HTTP_AUTHORIZATION"].split()[1]
        self.client.post("/login/", data={"token": token}, content_type="application/json")
        [log] = drain_log_queue()
        self.assertEqual(log["url_name"], "login")
        self.assertEqual(log["user_id"], self.user.id)

    def test_history_apis_and_admin_are_not_logged(self):
        self.client.get("/activity-logs/user-history/", **self.auth_header(self.user))
        self.client.get("/admin/", **self.auth_header(self.user))
        self.assertEqual(drain_log_queue(), [])

    def test_remove_data_keys(self):
        with override_settings(DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS=["country", "headers"]):
            Client().get("/ping/", **self.auth_header(self.user))
        [log] = drain_log_queue()
        self.assertNotIn("country", log)
        self.assertNotIn("headers", log)

    def test_signal_listeners_receive_log(self):
        received = []

        def listener(**kwargs):
            received.append(kwargs)

        ACTIVITY_TRACKER_SIGNAL.listen += listener
        self.addCleanup(ACTIVITY_TRACKER_SIGNAL.listen.__isub__, listener)
        with override_settings(DRF_ACTIVITY_TRACKER_SIGNAL=True):
            Client().get("/ping/", **self.auth_header(self.user))

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["url_name"], "ping")

    def test_queued_logs_are_written_to_mongodb(self):
        self.client.get("/ping/", **self.auth_header(self.user))
        LOGGER_THREAD.flush()

        self.assertEqual(self.collection.count_documents({"url_name": "ping", "user_id": self.user.id}), 1)
