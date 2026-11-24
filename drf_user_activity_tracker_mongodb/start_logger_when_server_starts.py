from drf_user_activity_tracker_mongodb.utils import database_log_enabled

LOGGER_THREAD = None

if database_log_enabled():
    from drf_user_activity_tracker_mongodb.insert_log_into_database import InsertLogIntoDatabase
    import threading

    LOG_THREAD_NAME = 'insert_log_into_database'

    already_exists = any(t.name == LOG_THREAD_NAME for t in threading.enumerate())

    if not already_exists:
        t = InsertLogIntoDatabase()
        t.daemon = True
        t.name = LOG_THREAD_NAME
        t.start()
        LOGGER_THREAD = t
