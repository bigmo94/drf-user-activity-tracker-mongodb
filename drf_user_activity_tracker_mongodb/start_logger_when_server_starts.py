from drf_user_activity_tracker_mongodb.utils import database_log_enabled

LOGGER_THREAD = None

if database_log_enabled():
    from drf_user_activity_tracker_mongodb.insert_log_into_database import InsertLogIntoDatabase

    # One per process. Its saving thread starts now, and again in every worker forked from this process.
    LOGGER_THREAD = InsertLogIntoDatabase()
    LOGGER_THREAD.start()
