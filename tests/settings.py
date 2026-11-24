SECRET_KEY = "tests-only-secret-key-which-is-long-enough-for-hs256"
DEBUG = False
ALLOWED_HOSTS = ["testserver", "example.com"]
ROOT_URLCONF = "tests.urls"
USE_TZ = True
TIME_ZONE = "UTC"
# Most projects use BigAutoField; the app must not generate migrations because of it.
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_user_activity_tracker_mongodb",
]

MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "drf_user_activity_tracker_mongodb.middleware.activity_tracker_middleware.ActivityTrackerMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]

STATIC_URL = "/static/"

DRF_ACTIVITY_TRACKER_DATABASE = True
# The MongoClient is replaced by mongomock in tests (see tests/base.py).
DRF_ACTIVITY_TRACKER_MONGO_CONNECTION = "mongodb://localhost:27017"
DRF_ACTIVITY_TRACKER_MONGO_DB_NAME = "activity_tracker_tests"
DRF_ACTIVITY_TRACKER_MONGO_DB_COLLECTION_NAME = "logs"
# Keep the background thread from flushing on its own; tests flush the queue explicitly.
DRF_ACTIVITY_TRACKER_INTERVAL = 3600
DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE = 10000
DRF_ACTIVITY_TRACKER_DJANGO_ADMIN_LIMIT = 2
