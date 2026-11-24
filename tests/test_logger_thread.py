"""The background thread must save every log it can, never block requests and never stop running."""
import threading
import time
from unittest import mock

import bson
from django.test import override_settings
from pymongo.errors import (BulkWriteError, DocumentTooLarge, ExecutionTimeout, OperationFailure,
                            ServerSelectionTimeoutError)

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


def writer():
    """A writer whose saving thread never starts, so each test decides when logs are flushed."""
    instance = InsertLogIntoDatabase()
    instance._worker = "not started in tests"
    return instance


def log(**fields):
    return {"url_name": "ping", "user_id": 1, "body": {}, **fields}


class LoggerThreadTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(MyCollection, "save", pymongo_like_save),
                        # Index maintenance has its own tests; keep its thread out of these.
                        mock.patch.object(InsertLogIntoDatabase, "_start_index_maintenance")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_put_never_blocks_and_drops_logs_when_full(self):
        thread = writer()
        for i in range(thread.capacity + 5):
            thread.put_log_data(log(i=i))

        self.assertEqual(thread._queue.qsize(), thread.capacity)
        with self.assertLogs("error", "WARNING") as logs:
            thread.flush()
        self.assertIn("dropped 5 log(s)", logs.output[0])
        self.assertEqual(self.collection.count_documents({}), thread.capacity)

    @override_settings(DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE=3)
    def test_full_batch_wakes_the_thread(self):
        thread = writer()
        thread.put_log_data(log())
        thread.put_log_data(log())
        self.assertFalse(thread._wakeup.is_set())
        thread.put_log_data(log())
        self.assertTrue(thread._wakeup.is_set())
        thread.flush()

    def test_unencodable_log_does_not_lose_the_others(self):
        thread = writer()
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
        thread = writer()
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
            thread._insert([dict(doc) for doc in documents], 30)
        self.assertEqual(self.collection.count_documents({}), 3)

    def test_error_messages_never_contain_log_data(self):
        thread = writer()
        thread.put_log_data(log(headers={"AUTHORIZATION": "Bearer SECRET"}))
        error = BulkWriteError({"writeErrors": [{"index": 0, "code": 121, "errmsg": "validation failed",
                                                 "op": {"headers": {"AUTHORIZATION": "Bearer SECRET"}}}]})

        with mock.patch.object(MyCollection, "save", side_effect=error), self.assertLogs("error", "ERROR") as logs:
            thread.flush()

        self.assertIn("rejected 1 log(s) (error codes: [121])", logs.output[0])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_errors_never_stop_the_thread(self):
        thread = writer()
        with mock.patch.object(thread, "flush", side_effect=RuntimeError("bug")), \
                self.assertLogs("error", "ERROR") as logs:
            thread.run_once()
        self.assertIn("RuntimeError", logs.output[0])

    def test_each_process_starts_its_own_saving_thread(self):
        thread = InsertLogIntoDatabase()
        self.assertIsNone(thread._worker)
        thread.put_log_data(log())  # the first log in a process starts its saving thread
        first = thread._worker
        self.assertTrue(first.is_alive())

        thread._reset()  # what a worker forked from this process starts with (gunicorn --preload, uWSGI)
        self.assertIsNone(thread._worker)
        self.assertTrue(thread._queue.empty())
        thread.put_log_data(log())
        self.assertIsNot(thread._worker, first)
        self.assertTrue(thread._worker.is_alive())
        thread.flush()

    def test_remaining_logs_are_saved_when_the_process_exits(self):
        thread = writer()
        thread.put_log_data(log(n=1))
        thread.put_log_data(log(n=2))
        thread._flush_at_exit()
        self.assertEqual(sorted(doc["n"] for doc in self.collection.find()), [1, 2])

    def test_exit_with_mongodb_down_reports_lost_logs(self):
        thread = writer()
        thread.put_log_data(log())
        with mock.patch.object(MyCollection, "save", side_effect=ServerSelectionTimeoutError("down")), \
                self.assertLogs("error", "ERROR") as logs:
            thread._flush_at_exit()
        self.assertIn("1 log(s) were not saved before the process exited", logs.output[0])

    def test_exit_does_not_wait_for_a_stuck_write(self):
        thread = writer()
        thread.put_log_data(log())
        thread._flush_lock.acquire()  # the saving thread is stuck in a write
        self.addCleanup(thread._take_batch)
        self.addCleanup(thread._flush_lock.release)
        started = time.monotonic()
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.EXIT_TIMEOUT", 0.1), \
                self.assertLogs("error", "ERROR"):
            thread._flush_at_exit()
        self.assertLess(time.monotonic() - started, 2)

    def test_too_slow_write_is_retried(self):
        thread = writer()
        thread.put_log_data(log(n=1))
        slow = ExecutionTimeout("operation exceeded time limit", code=50)
        with mock.patch.object(MyCollection, "save", side_effect=slow), self.assertLogs("error", "WARNING"):
            thread.flush()
        self.assertEqual(self.collection.count_documents({}), 0)
        thread.flush()
        self.assertEqual(self.collection.count_documents({}), 1)

    @override_settings(DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE=0, DRF_ACTIVITY_TRACKER_INTERVAL="10")
    def test_invalid_settings_fall_back_to_defaults(self):
        with self.assertLogs("error", "WARNING") as logs:
            thread = writer()
        self.assertEqual(thread.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE, 50)
        self.assertEqual(thread.DRF_ACTIVITY_TRACKER_INTERVAL, 10)
        self.assertEqual(len(logs.output), 2)


class IndexTests(MongoTestCase):

    def maintain_indexes(self, **settings_overrides):
        """Run a flush and wait for the index thread it starts (index builds don't block flushes)."""
        thread = writer()
        with override_settings(**settings_overrides):
            thread.flush()
            if thread._index_thread is not None:
                thread._index_thread.join(10)
        return thread

    def indexes(self):
        return self.collection.index_information()

    def test_indexes_for_every_query_are_created(self):
        self.maintain_indexes()

        indexes = self.indexes()
        self.assertEqual(indexes["drf_activity_tracker_created_time"]["key"], [("created_time", 1)])
        self.assertEqual(indexes["drf_activity_tracker_user_id"]["key"], [("user_id", 1), ("created_time", -1)])
        self.assertEqual(indexes["drf_activity_tracker_url_name"]["key"], [("url_name", 1), ("created_time", -1)])
        self.assertNotIn("expireAfterSeconds", indexes["drf_activity_tracker_created_time"])

    def test_indexes_are_created_once_per_process(self):
        thread = self.maintain_indexes()
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.ensure_indexes") as ensure:
            thread.flush()
        ensure.assert_not_called()

    def test_saving_logs_does_not_wait_for_index_builds(self):
        building = threading.Event()
        finished = threading.Event()

        def slow_ensure_indexes(collection, seconds):
            building.set()
            finished.wait(10)

        thread = writer()
        thread.put_log_data(log())
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.ensure_indexes",
                        side_effect=slow_ensure_indexes):
            thread.flush()
            self.assertTrue(building.wait(10))
            self.assertEqual(self.collection.count_documents({}), 1)  # saved while the build is running
            finished.set()
            thread._index_thread.join(10)

    def test_existing_index_with_the_same_fields_is_reused(self):
        self.collection.create_index([("user_id", 1), ("created_time", -1)], name="my_user_index")
        self.maintain_indexes()
        indexes = self.indexes()
        self.assertIn("my_user_index", indexes)
        self.assertNotIn("drf_activity_tracker_user_id", indexes)

    def test_other_indexes_are_not_touched(self):
        self.collection.create_index("status_code", name="by_status")
        self.maintain_indexes(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=7)
        self.maintain_indexes()
        self.assertIn("by_status", self.indexes())

    def test_retention_is_added_changed_and_removed(self):
        self.maintain_indexes(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=30)
        index = self.indexes()["drf_activity_tracker_created_time"]
        self.assertEqual(index["key"], [("created_time", 1)])
        self.assertEqual(index["expireAfterSeconds"], 30 * 24 * 60 * 60)

        self.maintain_indexes(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=0.5)
        self.assertEqual(self.indexes()["drf_activity_tracker_created_time"]["expireAfterSeconds"], 12 * 60 * 60)

        self.maintain_indexes()  # setting removed: logs are kept forever, the index stays for queries
        self.assertNotIn("expireAfterSeconds", self.indexes()["drf_activity_tracker_created_time"])

    def test_retention_is_not_applied_over_an_existing_created_time_index(self):
        self.collection.create_index([("created_time", 1)], name="my_time_index")
        with self.assertLogs("error", "WARNING") as logs:
            self.maintain_indexes(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=7)
        self.assertIn("my_time_index", logs.output[0])
        self.assertNotIn("expireAfterSeconds", self.indexes()["my_time_index"])

    def test_invalid_retention_is_ignored(self):
        with self.assertLogs("error", "WARNING"):
            self.maintain_indexes(DRF_ACTIVITY_TRACKER_RETENTION_DAYS=-1)
        self.assertNotIn("expireAfterSeconds", self.indexes()["drf_activity_tracker_created_time"])

    def test_retried_when_mongodb_is_unreachable(self):
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.ensure_indexes",
                        side_effect=ServerSelectionTimeoutError("down")):
            thread = self.maintain_indexes()
        self.assertNotIn("drf_activity_tracker_user_id", self.indexes())

        thread.flush()
        thread._index_thread.join(10)
        self.assertIn("drf_activity_tracker_user_id", self.indexes())

    def test_missing_privilege_is_reported_once(self):
        denied = OperationFailure("not authorized to create indexes", code=13)
        with mock.patch("drf_user_activity_tracker_mongodb.insert_log_into_database.ensure_indexes",
                        side_effect=denied) as ensure, self.assertLogs("error", "ERROR") as logs:
            thread = self.maintain_indexes()
            thread.flush()
        self.assertEqual(ensure.call_count, 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("OperationFailure", logs.output[0])
