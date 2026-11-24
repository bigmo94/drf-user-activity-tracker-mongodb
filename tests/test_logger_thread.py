"""The background thread must save every log it can, never block requests and never stop running."""
from unittest import mock

import bson
from django.test import override_settings
from pymongo.errors import BulkWriteError, DocumentTooLarge, ServerSelectionTimeoutError

from drf_user_activity_tracker_mongodb import utils
from drf_user_activity_tracker_mongodb.insert_log_into_database import InsertLogIntoDatabase
from drf_user_activity_tracker_mongodb.utils import MyCollection
from tests.base import MongoTestCase

real_save = MyCollection.save


def pymongo_like_save(self, documents):
    """mongomock skips BSON encoding; pymongo encodes every document before sending the batch."""
    for document in documents:
        if len(bson.encode(document)) > 16 * 1024 * 1024:
            raise DocumentTooLarge("too large")
    return real_save(self, documents)


def log(**fields):
    return {"url_name": "ping", "user_id": 1, "body": {}, **fields}


class LoggerThreadTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(MyCollection, "save", pymongo_like_save)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_put_never_blocks_and_drops_logs_when_full(self):
        thread = InsertLogIntoDatabase()
        for i in range(thread.capacity + 5):
            thread.put_log_data(log(i=i))

        self.assertEqual(thread._queue.qsize(), thread.capacity)
        with self.assertLogs("error", "WARNING") as logs:
            thread.flush()
        self.assertIn("dropped 5 log(s)", logs.output[0])
        self.assertEqual(self.collection.count_documents({}), thread.capacity)

    @override_settings(DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE=3)
    def test_full_batch_wakes_the_thread(self):
        thread = InsertLogIntoDatabase()
        thread.put_log_data(log())
        thread.put_log_data(log())
        self.assertFalse(thread._wakeup.is_set())
        thread.put_log_data(log())
        self.assertTrue(thread._wakeup.is_set())

    def test_unencodable_log_does_not_lose_the_others(self):
        thread = InsertLogIntoDatabase()
        thread.put_log_data(log(n=1))
        thread.put_log_data(log(n=2, body={"a\x00b": 1}))   # NUL byte in a key
        thread.put_log_data(log(n=3, body={"big": 2 ** 70}))  # integer over 8 bytes
        thread.put_log_data(log(n=4, response="x" * (17 * 1024 * 1024)))  # over MongoDB's 16 MiB limit
        thread.put_log_data(log(n=5))

        thread.flush()

        stored = {doc["n"]: doc for doc in self.collection.find()}
        self.assertEqual(sorted(stored), [1, 2, 3, 4, 5])
        self.assertEqual(stored[1]["body"], {})
        self.assertIsInstance(stored[2]["body"], str)
        self.assertIsInstance(stored[3]["body"], str)
        self.assertLess(len(stored[4]["response"]), 2 * 1024 * 1024)

    def test_unreachable_mongodb_is_retried_without_duplicates(self):
        thread = InsertLogIntoDatabase()
        thread.put_log_data(log(n=1))
        thread.put_log_data(log(n=2))

        with mock.patch.object(MyCollection, "save", side_effect=ServerSelectionTimeoutError("down")), \
                self.assertLogs("error", "WARNING"):
            thread.flush()
        self.assertEqual(self.collection.count_documents({}), 0)

        thread.put_log_data(log(n=3))
        thread.flush()
        self.assertEqual(sorted(doc["n"] for doc in self.collection.find()), [1, 2, 3])

        # Logs that reached MongoDB before the connection dropped are not stored twice.
        documents = list(self.collection.find())
        with self.assertNoLogs("error", "ERROR"):
            thread._insert([dict(doc) for doc in documents])
        self.assertEqual(self.collection.count_documents({}), 3)

    def test_error_messages_never_contain_log_data(self):
        thread = InsertLogIntoDatabase()
        thread.put_log_data(log(headers={"AUTHORIZATION": "Bearer SECRET"}))
        error = BulkWriteError({"writeErrors": [{"index": 0, "code": 121, "errmsg": "validation failed",
                                                 "op": {"headers": {"AUTHORIZATION": "Bearer SECRET"}}}]})

        with mock.patch.object(MyCollection, "save", side_effect=error), self.assertLogs("error", "ERROR") as logs:
            thread.flush()

        self.assertIn("rejected 1 log(s) (error codes: [121])", logs.output[0])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_errors_never_stop_the_thread(self):
        thread = InsertLogIntoDatabase()
        with mock.patch.object(thread, "flush", side_effect=RuntimeError("bug")), \
                self.assertLogs("error", "ERROR") as logs:
            thread.run_once()
        self.assertIn("RuntimeError", logs.output[0])

    @override_settings(DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE=0, DRF_ACTIVITY_TRACKER_INTERVAL="10")
    def test_invalid_settings_fall_back_to_defaults(self):
        with self.assertLogs("error", "WARNING") as logs:
            thread = InsertLogIntoDatabase()
        self.assertEqual(thread.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE, 50)
        self.assertEqual(thread.DRF_ACTIVITY_TRACKER_INTERVAL, 10)
        self.assertEqual(len(logs.output), 2)


class RetentionTests(MongoTestCase):

    def retention_index(self):
        return self.collection.index_information().get(utils.RETENTION_INDEX_NAME)

    def test_no_retention_by_default(self):
        InsertLogIntoDatabase().flush()
        self.assertIsNone(self.retention_index())

    def test_retention_is_added_changed_and_removed(self):
        with override_settings(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=30):
            InsertLogIntoDatabase().flush()
        index = self.retention_index()
        self.assertEqual(index["key"], [("created_time", 1)])
        self.assertEqual(index["expireAfterSeconds"], 30 * 24 * 60 * 60)

        with override_settings(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=0.5):
            InsertLogIntoDatabase().flush()
        self.assertEqual(self.retention_index()["expireAfterSeconds"], 12 * 60 * 60)

        InsertLogIntoDatabase().flush()  # setting removed
        self.assertIsNone(self.retention_index())

    def test_other_indexes_are_not_touched(self):
        self.collection.create_index("user_id", name="by_user")
        with override_settings(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=7):
            InsertLogIntoDatabase().flush()
        InsertLogIntoDatabase().flush()
        self.assertIn("by_user", self.collection.index_information())

    @override_settings(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=-1)
    def test_invalid_retention_is_ignored(self):
        with self.assertLogs("error", "WARNING"):
            InsertLogIntoDatabase().flush()
        self.assertIsNone(self.retention_index())

    @override_settings(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=7)
    def test_retention_is_retried_when_mongodb_is_unreachable(self):
        thread = InsertLogIntoDatabase()
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.apply_retention_policy",
                        side_effect=ServerSelectionTimeoutError("down")), \
                self.assertLogs("error", "ERROR"):
            thread.flush()
        self.assertIsNone(self.retention_index())

        thread.flush()
        self.assertEqual(self.retention_index()["expireAfterSeconds"], 7 * 24 * 60 * 60)
