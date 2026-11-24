import atexit
import logging
import os
import queue
import threading
from threading import Thread

import pymongo
from bson import ObjectId
from bson.errors import BSONError
from django.conf import settings
from pymongo.errors import BulkWriteError, ConnectionFailure, PyMongoError

from drf_user_activity_tracker_mongodb.utils import MyCollection, ensure_indexes, get_retention_seconds, make_storable

logger = logging.getLogger('error')

LOG_THREAD_NAME = 'insert_log_into_database'
DUPLICATE_KEY_ERRORS = {11000, 11001}
# Raised by pymongo while encoding documents, before anything is sent to MongoDB.
ENCODING_ERRORS = (BSONError, OverflowError, ValueError, TypeError, RecursionError)
# Longest one insert may take, so a MongoDB that stops answering can't block saving forever.
WRITE_TIMEOUT = 30
# Longest a process may spend saving its remaining logs when it exits.
EXIT_TIMEOUT = 5


def _positive_int_setting(name, default):
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        logger.warning('DRF ACTIVITY TRACKER: %s must be a positive integer; using %s.', name, default)
        return default
    return value


def _is_retryable(error):
    """MongoDB was unreachable or too slow: the same logs can be sent again later."""
    return isinstance(error, ConnectionFailure) or getattr(error, 'timeout', False)


class InsertLogIntoDatabase:
    """
    Saves logs to MongoDB from a background thread.

    * Request threads only call ``put_log_data``, which never blocks and never touches MongoDB.
    * Every process has its own saving thread, started with the first log the process produces.
      Servers that load the app and then fork workers (gunicorn --preload, uWSGI) need one per worker,
      because threads don't survive a fork.
    * Logs still queued when a process exits normally (worker restart, deploy) are saved first.
    * Nothing here raises: errors are logged (without log contents).
    """

    def __init__(self):
        # Number of queued logs that triggers an insert before the interval ends.
        self.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE = _positive_int_setting('DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE', 50)
        # Seconds between inserts when fewer logs are queued.
        self.DRF_ACTIVITY_TRACKER_INTERVAL = _positive_int_setting('DRF_ACTIVITY_TRACKER_INTERVAL', 10)

        # Logs are held in memory while MongoDB is slow or unreachable. Past this many, new logs are
        # dropped rather than slowing requests down or using unbounded memory.
        self.capacity = max(self.DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE * 20, 1000)
        self._indexes_done = False
        self._reset()
        if hasattr(os, 'register_at_fork'):
            os.register_at_fork(after_in_child=self._reset)
        atexit.register(self._flush_at_exit)

    def _reset(self):
        """
        Fresh state for the current process. Also runs in every forked child: the parent's threads
        don't exist there and its locks may have been held at the moment of the fork.
        """
        self._queue = queue.Queue(maxsize=self.capacity)
        self._wakeup = threading.Event()
        self._flush_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._worker = None
        self._index_thread = None
        self._retry = []  # logs whose insert failed because MongoDB was unreachable or too slow
        self._dropped = 0

    def start(self):
        """Start this process's saving thread, unless it is already running."""
        with self._start_lock:
            if self._worker is None:
                worker = Thread(target=self.run, name=LOG_THREAD_NAME, daemon=True)
                worker.start()
                self._worker = worker

    # Called from request threads. Must stay fast and must never block.
    def put_log_data(self, data):
        if self._worker is None:
            self.start()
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
        self._start_index_maintenance()
        with self._flush_lock:
            if self._dropped:
                dropped, self._dropped = self._dropped, 0
                logger.warning('DRF ACTIVITY TRACKER: dropped %d log(s) because the queue was full '
                               '(MongoDB is too slow or unreachable).', dropped)
            batch = self._take_batch()
            if batch:
                self._insert(batch, WRITE_TIMEOUT)

    def _take_batch(self):
        batch, self._retry = self._retry, []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                return batch

    def _flush_at_exit(self):
        """Save what is still queued when the process exits, for at most about EXIT_TIMEOUT seconds."""
        try:
            if self._queue.empty() and not self._retry:
                return
            if not self._flush_lock.acquire(timeout=EXIT_TIMEOUT):
                logger.error('DRF ACTIVITY TRACKER: %d log(s) were not saved before the process exited '
                             '(MongoDB too slow).', self._queue.qsize())
                return
            try:
                batch = self._take_batch()
                self._insert(batch, EXIT_TIMEOUT, final=True)
            finally:
                self._flush_lock.release()
        except Exception as e:  # noqa: BLE001
            logger.error('DRF ACTIVITY TRACKER: could not save logs before the process exited (%s)', type(e).__name__)

    def _start_index_maintenance(self):
        # Building an index on a large existing collection can take minutes, so it runs in its own
        # thread and saving logs is never held up by it.
        if self._indexes_done or (self._index_thread is not None and self._index_thread.is_alive()):
            return
        self._index_thread = Thread(target=self._ensure_indexes, name='drf_activity_tracker_indexes', daemon=True)
        self._index_thread.start()

    def _ensure_indexes(self):
        seconds = get_retention_seconds()
        if seconds is False:
            logger.warning('DRF ACTIVITY TRACKER: DRF_ACTIVITY_TRACKER_RETENTION_DAYS must be a positive number; '
                           'logs are not being deleted.')
            seconds = None
        try:
            ensure_indexes(MyCollection().collection, seconds)
        except ConnectionFailure:
            return  # MongoDB is unreachable; tried again on the next flush
        except Exception as e:  # noqa: BLE001
            # E.g. the MongoDB user lacks the createIndex privilege. Reported once, not every flush.
            logger.error('DRF ACTIVITY TRACKER: could not create the indexes for the logs collection (%s). Queries '
                         'stay slow until they exist; see "Indexes" in the README to create them by hand.',
                         type(e).__name__)
        self._indexes_done = True

    def _insert(self, batch, timeout, final=False):
        # A fixed _id makes a retry safe: documents that did reach MongoDB are rejected as duplicates.
        for document in batch:
            document.setdefault('_id', ObjectId())
        try:
            self._insert_many(batch, timeout)
        except ENCODING_ERRORS:
            # At least one log can't be encoded (e.g. a crafted request body). Fix or skip only those.
            storable = []
            for document in batch:
                safe = make_storable(document)
                if safe is not None:
                    storable.append(safe)
            if len(storable) < len(batch):
                logger.error('DRF ACTIVITY TRACKER: %d log(s) could not be stored.', len(batch) - len(storable))
            if storable:
                try:
                    self._insert_many(storable, timeout)
                except Exception as e:  # noqa: BLE001
                    self._failed(storable, e, final)
        except Exception as e:  # noqa: BLE001
            self._failed(batch, e, final)

    def _insert_many(self, batch, timeout):
        try:
            with pymongo.timeout(timeout):
                MyCollection().save(batch)
        except BulkWriteError as e:
            if e.timeout:
                raise
            # The other documents were stored. Duplicates only mean a retried log was already saved.
            # Never log str(e): it contains the full documents, including request data.
            errors = [error for error in e.details.get('writeErrors', [])
                      if error.get('code') not in DUPLICATE_KEY_ERRORS]
            if errors:
                logger.error('DRF ACTIVITY TRACKER: MongoDB rejected %d log(s) (error codes: %s)',
                             len(errors), sorted({error.get('code') for error in errors}))

    def _failed(self, batch, error, final):
        if not _is_retryable(error):
            logger.error('DRF ACTIVITY TRACKER: could not store %d log(s) (%s)', len(batch), type(error).__name__)
        elif final:
            logger.error('DRF ACTIVITY TRACKER: MongoDB is unreachable (%s); %d log(s) were not saved before '
                         'the process exited.', type(error).__name__, len(batch))
        else:
            self._retry = batch[-self.capacity:]
            dropped = len(batch) - len(self._retry)
            logger.warning('DRF ACTIVITY TRACKER: MongoDB is unreachable (%s); %d log(s) will be retried%s.',
                           type(error).__name__, len(self._retry), f', {dropped} dropped' if dropped else '')
