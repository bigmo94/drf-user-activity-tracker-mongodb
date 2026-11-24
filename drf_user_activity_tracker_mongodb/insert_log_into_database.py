import logging
import queue
import threading
from threading import Thread

from bson import ObjectId
from bson.errors import BSONError
from django.conf import settings
from pymongo.errors import BulkWriteError, ConnectionFailure, PyMongoError

from drf_user_activity_tracker_mongodb.utils import (MyCollection, apply_retention_policy, get_retention_seconds,
                                                     make_storable)

logger = logging.getLogger('error')

DUPLICATE_KEY_ERRORS = {11000, 11001}
# Raised by pymongo while encoding documents, before anything is sent to MongoDB.
ENCODING_ERRORS = (BSONError, OverflowError, ValueError, TypeError, RecursionError)


def _positive_int_setting(name, default):
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        logger.warning('DRF ACTIVITY TRACKER: %s must be a positive integer; using %s.', name, default)
        return default
    return value


class InsertLogIntoDatabase(Thread):
    """
    Background thread that writes queued logs to MongoDB.

    Request threads only call ``put_log_data``, which never blocks and never touches MongoDB.
    Nothing in this thread raises: errors are logged (without log contents) and the thread keeps going.
    """

    def __init__(self):
        super().__init__(daemon=True)

        # Number of queued logs that triggers an insert before the interval ends.
        self.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE = _positive_int_setting('DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE', 50)
        # Seconds between inserts when fewer logs are queued.
        self.DRF_ACTIVITY_TRACKER_INTERVAL = _positive_int_setting('DRF_ACTIVITY_TRACKER_INTERVAL', 10)

        # Logs are held in memory while MongoDB is slow or unreachable. Past this many, new logs are
        # dropped rather than slowing requests down or using unbounded memory.
        self.capacity = max(self.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE * 20, 1000)
        self._queue = queue.Queue(maxsize=self.capacity)
        self._wakeup = threading.Event()
        self._retry = []  # logs whose insert failed because MongoDB was unreachable
        self._dropped = 0
        self._retention_applied = False

    # Called from request threads. Must stay fast and must never raise or block.
    def put_log_data(self, data):
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            self._dropped += 1
            return
        if self._queue.qsize() >= self.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE:
            self._wakeup.set()

    def run(self) -> None:
        while True:
            self._wakeup.wait(self.DRF_ACTIVITY_TRACKER_INTERVAL)
            self._wakeup.clear()
            self.run_once()

    def run_once(self):
        try:
            self.flush()
        except Exception as e:  # noqa: BLE001  (the thread must never die)
            logger.error('DRF ACTIVITY TRACKER: unexpected error while saving logs (%s)', type(e).__name__)

    def flush(self):
        if not self._retention_applied:
            self._apply_retention()

        if self._dropped:
            dropped, self._dropped = self._dropped, 0
            logger.warning('DRF ACTIVITY TRACKER: dropped %d log(s) because the queue was full '
                           '(MongoDB is too slow or unreachable).', dropped)

        batch, self._retry = self._retry, []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if batch:
            self._insert(batch)

    def _apply_retention(self):
        seconds = get_retention_seconds()
        if seconds is False:
            logger.warning('DRF ACTIVITY TRACKER: DRF_ACTIVITY_TRACKER_RETENTION_DAYS must be a positive number; '
                           'logs are not being deleted.')
            self._retention_applied = True
            return
        try:
            apply_retention_policy(MyCollection().collection, seconds)
            self._retention_applied = True
        except Exception as e:  # noqa: BLE001  (retried on the next flush)
            logger.error('DRF ACTIVITY TRACKER: could not apply the log retention policy (%s)', type(e).__name__)

    def _insert(self, batch):
        # A fixed _id makes a retry safe: documents that did reach MongoDB are rejected as duplicates.
        for document in batch:
            document.setdefault('_id', ObjectId())
        try:
            self._insert_many(batch)
        except ENCODING_ERRORS:
            # At least one log can't be encoded (e.g. a crafted request body). Fix or skip only those.
            storable = []
            for document in batch:
                safe = make_storable(document)
                if safe is not None:
                    storable.append(safe)
            if len(storable) < len(batch):
                logger.error('DRF ACTIVITY TRACKER: %d log(s) could not be stored.', len(batch) - len(storable))
            self._insert_with_retry(storable)
        except ConnectionFailure as e:
            self._keep_for_retry(batch, e)
        except PyMongoError as e:
            logger.error('DRF ACTIVITY TRACKER: could not store %d log(s) (%s)', len(batch), type(e).__name__)

    def _insert_with_retry(self, batch):
        if not batch:
            return
        try:
            self._insert_many(batch)
        except ConnectionFailure as e:
            self._keep_for_retry(batch, e)
        except Exception as e:  # noqa: BLE001
            logger.error('DRF ACTIVITY TRACKER: could not store %d log(s) (%s)', len(batch), type(e).__name__)

    def _insert_many(self, batch):
        try:
            MyCollection().save(batch)
        except BulkWriteError as e:
            # The other documents were stored. Duplicates only mean a retried log was already saved.
            # Never log str(e): it contains the full documents, including request data.
            errors = [error for error in e.details.get('writeErrors', [])
                      if error.get('code') not in DUPLICATE_KEY_ERRORS]
            if errors:
                logger.error('DRF ACTIVITY TRACKER: MongoDB rejected %d log(s) (error codes: %s)',
                             len(errors), sorted({error.get('code') for error in errors}))

    def _keep_for_retry(self, batch, error):
        self._retry = batch[-self.capacity:]
        dropped = len(batch) - len(self._retry)
        logger.warning('DRF ACTIVITY TRACKER: MongoDB is unreachable (%s); %d log(s) will be retried%s.',
                       type(error).__name__, len(self._retry), f', {dropped} dropped' if dropped else '')
