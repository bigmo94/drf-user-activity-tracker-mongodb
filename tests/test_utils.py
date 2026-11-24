from datetime import datetime, timedelta
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.apps import apps
from django.core.management import call_command
from django.core.paginator import EmptyPage
from django.http import QueryDict
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from drf_user_activity_tracker_mongodb import utils
from drf_user_activity_tracker_mongodb.templatetags.tagger import clean_url_encode
from drf_user_activity_tracker_mongodb.utils import (CustomPaginator, ParamsHandler, get_raw_uri,
                                                     mask_sensitive_data)
from tests.base import MongoTestCase


class UtilsTests(SimpleTestCase):

    def test_mask_sensitive_data(self):
        data = {"password": "x", "a": {"refresh": "y", "b": [{"access": "z"}, "keep"]}, "user": "u"}
        self.assertEqual(mask_sensitive_data(data), {
            "password": "***FILTERED***",
            "a": {"refresh": "***FILTERED***", "b": [{"access": "***FILTERED***"}, "keep"]},
            "user": "u",
        })

    def test_get_raw_uri_skips_allowed_hosts_check(self):
        request = RequestFactory().get("/a/?b=1", HTTP_HOST="not-allowed.test")
        self.assertEqual(get_raw_uri(request), "http://not-allowed.test/a/?b=1")

    def test_paginator_raises_empty_page_for_out_of_range_numbers(self):
        paginator = CustomPaginator(dataset=[1, 2], data_count=5, per_page=2)
        self.assertEqual(paginator.num_pages, 3)
        for number in (0, 4):
            with self.subTest(number=number), self.assertRaises(EmptyPage):
                paginator.page(number)

    def test_elided_page_range(self):
        paginator = CustomPaginator(dataset=[], data_count=100, per_page=2)
        pages = list(paginator.get_elided_page_range(25))
        self.assertEqual(pages[:3], [1, 2, CustomPaginator.ELLIPSIS])
        self.assertEqual(pages[-3:], [CustomPaginator.ELLIPSIS, 49, 50])

    def test_clean_url_encode_removes_keys(self):
        query = QueryDict("page=3&status=200&q=5")
        self.assertEqual(clean_url_encode(query, "status", "page"), "q=5")
        self.assertEqual(clean_url_encode(query, "missing"), "page=3&status=200&q=5")

    @override_settings(TIME_ZONE="Asia/Tehran")
    def test_time_filters_use_local_day_boundaries(self):
        fixed_now = datetime(2025, 3, 10, 22, 0, tzinfo=ZoneInfo("UTC"))  # 01:30 on Mar 11 in Tehran
        local_midnight = datetime(2025, 3, 11, tzinfo=ZoneInfo("Asia/Tehran"))
        request = RequestFactory().get("/")
        with mock.patch.object(timezone, "now", return_value=fixed_now):
            def delta(value):
                request.GET = QueryDict(f"created_time={value}")
                return ParamsHandler(request).get_time_delta()

            self.assertEqual(delta("today"), {"$lte": fixed_now, "$gte": local_midnight})
            self.assertEqual(delta("past_7_days")["$gte"], local_midnight - timedelta(days=7))
            self.assertEqual(delta("this_month")["$gte"], datetime(2025, 3, 1, tzinfo=ZoneInfo("Asia/Tehran")))
            self.assertEqual(delta("this_year")["$gte"], datetime(2025, 1, 1, tzinfo=ZoneInfo("Asia/Tehran")))
            self.assertIsNone(delta("unknown"))


class MongoClientTests(MongoTestCase):

    def test_client_is_shared(self):
        self.assertIs(utils.MyCollection().collection.database.client, self.mongo_client)
        utils.MyCollection().data_count()
        utils.MyCollection().list()
        self.mongo_client_class.assert_called_once()

    def test_client_is_recreated_after_fork(self):
        utils.get_mongo_client()
        with mock.patch.object(utils.os, "getpid", return_value=-1):
            utils.get_mongo_client()
        self.assertEqual(self.mongo_client_class.call_count, 2)


class ProjectIntegrationTests(TestCase):

    def test_app_config(self):
        config = apps.get_app_config("drf_user_activity_tracker_mongodb")
        self.assertEqual(type(config).__name__, "LoggerConfig")
        self.assertEqual(config.default_auto_field, "django.db.models.AutoField")

    def test_system_checks_pass(self):
        out = StringIO()
        call_command("check", stdout=out, stderr=out)
        self.assertIn("no issues", out.getvalue())

    def test_no_missing_migrations(self):
        out = StringIO()
        call_command("makemigrations", "drf_user_activity_tracker_mongodb", "--check", "--dry-run", stdout=out)
        self.assertIn("No changes detected", out.getvalue())

    @override_settings(DRF_ACTIVITY_TRACKER_EVENT_NAME={})
    def test_get_url_names_command(self):
        out = StringIO()
        call_command("get_url_names", stdout=out)
        self.assertIn('"user_history"', out.getvalue())
