from django.apps import AppConfig


class LoggerConfig(AppConfig):
    name = 'drf_user_activity_tracker_mongodb'
    verbose_name = 'DRF User Activity Tracker Mongodb'
    # Matches migrations/0001_initial.py regardless of the project's DEFAULT_AUTO_FIELD.
    default_auto_field = 'django.db.models.AutoField'
