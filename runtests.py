#!/usr/bin/env python
"""
Run the test suite without a MongoDB server (mongomock is used instead).

    pip install -e ".[test]"
    python runtests.py                       # all tests
    python runtests.py tests.test_admin      # one module
"""
import os
import sys
import warnings

import django
from django.conf import settings
from django.test.utils import get_runner


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
    # Deprecation warnings raised from this package's own code fail the run, so APIs that
    # are going away in Python or Django are caught before they are removed.
    warnings.filterwarnings("error", category=DeprecationWarning, module=r"drf_user_activity_tracker_mongodb(\.|$)")
    django.setup()
    test_runner = get_runner(settings)(verbosity=2)
    failures = test_runner.run_tests(sys.argv[1:] or ["tests"])
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
