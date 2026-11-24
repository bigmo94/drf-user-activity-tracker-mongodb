from datetime import timedelta
from unittest import mock

import mongomock
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from drf_user_activity_tracker_mongodb import utils
from drf_user_activity_tracker_mongodb.start_logger_when_server_starts import LOGGER_THREAD

User = get_user_model()


def drain_log_queue():
    """Return and remove everything the middleware queued for the background thread."""
    items = []
    while not LOGGER_THREAD._queue.empty():
        items.append(LOGGER_THREAD._queue.get())
    return items


class MongoTestCase(TestCase):
    """Runs every test against a fresh in-memory MongoDB (mongomock)."""

    def setUp(self):
        super().setUp()
        self.mongo_client = mongomock.MongoClient()
        patcher = mock.patch.object(utils, "MongoClient", return_value=self.mongo_client)
        self.mongo_client_class = patcher.start()
        self.addCleanup(patcher.stop)
        # Drop the per-process client cached by an earlier test.
        utils._mongo_client = None
        self.addCleanup(setattr, utils, "_mongo_client", None)
        # The shared logger thread would start index builds that outlive the test (see tests/test_logger_thread.py).
        indexes_patcher = mock.patch.object(LOGGER_THREAD, "_indexes_done", True)
        indexes_patcher.start()
        self.addCleanup(indexes_patcher.stop)

        self.collection = self.mongo_client[settings.DRF_ACTIVITY_TRACKER_MONGO_DB_NAME][
            settings.DRF_ACTIVITY_TRACKER_MONGO_DB_COLLECTION_NAME]
        drain_log_queue()
        self.addCleanup(drain_log_queue)

    def add_log(self, days_ago=0, **fields):
        doc = {
            "url_name": "ping",
            "url_path": "/ping/",
            "api": "http://testserver/ping/",
            "method": "GET",
            "user_id": 1,
            "status_code": 200,
            "client_ip_address": "127.0.0.1",
            "execution_time": 0.01,
            "created_time": timezone.now() - timedelta(days=days_ago),
        }
        doc.update(fields)
        return self.collection.insert_one(doc).inserted_id

    @staticmethod
    def auth_header(user):
        return {"HTTP_AUTHORIZATION": f"Bearer {AccessToken.for_user(user)}"}
