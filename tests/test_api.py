from datetime import timedelta
from unittest import mock

import mongomock

from django.contrib.auth.models import Permission
from django.test import override_settings
from django.utils import timezone

from drf_user_activity_tracker_mongodb import utils
from tests.base import MongoTestCase, User

USER_HISTORY = "/activity-logs/user-history/"
ADMIN_HISTORY = "/activity-logs/admin-history/"


class HistoryApiTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        self.alice = User.objects.create_user("alice", password="pw")
        self.bob = User.objects.create_user("bob", password="pw")
        self.add_log(user_id=self.alice.id, url_name="orders")
        self.add_log(user_id=self.alice.id, url_name="login", days_ago=10)
        self.add_log(user_id=self.bob.id, url_name="orders")

    def test_user_history_requires_authentication(self):
        self.assertEqual(self.client.get(USER_HISTORY).status_code, 401)

    def test_user_history_returns_only_own_logs(self):
        response = self.client.get(USER_HISTORY, **self.auth_header(self.alice))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(item["event_name"] for item in response.data), ["login", "orders"])
        self.assertEqual(set(response.data[0]), {"_id", "event_name", "created_time", "client_ip_address"})

    @override_settings(DRF_ACTIVITY_TRACKER_EVENT_NAME={"orders": "Redeem Card"})
    def test_event_names_can_be_renamed(self):
        response = self.client.get(USER_HISTORY, **self.auth_header(self.alice))
        self.assertIn("Redeem Card", [item["event_name"] for item in response.data])

    def test_user_history_date_filters(self):
        after = (timezone.now() - timedelta(days=2)).date().isoformat()

        response = self.client.get(USER_HISTORY, {"created_time_after": after}, **self.auth_header(self.alice))

        self.assertEqual([item["event_name"] for item in response.data], ["orders"])

    def test_invalid_date_range_is_rejected(self):
        response = self.client.get(USER_HISTORY, {"created_time_after": "2024-02-01", "created_time_before": "2024-01-01"},
                                   **self.auth_header(self.alice))
        self.assertEqual(response.status_code, 400)

    @override_settings(DRF_ACTIVITI_API_UNNECESSARY_URL_NAME=["login"])
    def test_unnecessary_url_names_are_hidden(self):
        response = self.client.get(USER_HISTORY, **self.auth_header(self.alice))
        self.assertEqual([item["event_name"] for item in response.data], ["orders"])

    @override_settings(DRF_ACTIVITI_API_LIMIT=1)
    def test_api_limit(self):
        response = self.client.get(USER_HISTORY, **self.auth_header(self.alice))
        self.assertEqual(len(response.data), 1)

    def test_admin_history_requires_permission(self):
        response = self.client.get(ADMIN_HISTORY, **self.auth_header(self.alice))
        self.assertEqual(response.status_code, 403)

    def test_admin_history_with_permission(self):
        self.alice.user_permissions.add(Permission.objects.get(codename="view_activitylog"))

        response = self.client.get(ADMIN_HISTORY, **self.auth_header(self.alice))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        self.assertIn("user_id", response.data[0])

    def test_lists_do_not_load_request_or_response_data(self):
        self.add_log(user_id=self.alice.id, headers={"AUTHORIZATION": "x"}, body={"a": 1}, response={"b": 2})
        collection = utils.MyCollection()
        for documents in (collection.api_list(user_id=self.alice.id), collection.list(user_id=self.alice.id)):
            for document in documents:
                self.assertFalse({"headers", "body", "response"} & set(document))

    def test_unfiltered_count_does_not_count_every_log(self):
        # pymongo's estimated_document_count reads collection metadata (mongomock fakes it with a count).
        with mock.patch.object(mongomock.Collection, "estimated_document_count", return_value=3) as estimated:
            self.assertEqual(utils.MyCollection().data_count(), 3)
            self.assertEqual(utils.MyCollection().data_count(user_id=self.alice.id), 2)
        estimated.assert_called_once()

    def test_logs_without_removed_fields_are_listed(self):
        self.collection.update_many({}, {"$unset": {"client_ip_address": ""}})
        response = self.client.get(USER_HISTORY, **self.auth_header(self.alice))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data[0]["client_ip_address"])

    @override_settings(DRF_ACTIVITI_API_UNNECESSARY_URL_NAME=["orders"])
    def test_admin_history_url_name_filter_is_not_overridden(self):
        self.alice.user_permissions.add(Permission.objects.get(codename="view_activitylog"))

        response = self.client.get(ADMIN_HISTORY, {"url_name": "orders"}, **self.auth_header(self.alice))

        self.assertEqual(len(response.data), 2)
        self.assertEqual({item["event_name"] for item in response.data}, {"orders"})
