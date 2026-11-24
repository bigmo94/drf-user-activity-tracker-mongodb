from unittest import mock

from django.test import RequestFactory, SimpleTestCase

from drf_user_activity_tracker_mongodb import utils
from drf_user_activity_tracker_mongodb.utils import (MASK, TOO_DEEP, get_client_ip, get_country_name, is_sensitive_key,
                                                     make_storable, mask_headers, mask_sensitive_data)


class SensitiveKeyTests(SimpleTestCase):

    def test_sensitive_keys(self):
        for key in ("password", "Password", "new_password", "oldPassword", "password2", "PASSWD", "token",
                    "csrfmiddlewaretoken", "refresh", "access", "api_key", "X-Api-Key", "apiKey", "client_secret",
                    "AWS_ACCESS_KEY", "private_key", "Authorization", "cookie", "card_number", "creditCardNumber",
                    "cvv", "CVC", "pin", "pin_code", "otp", "ssn", "sessionid"):
            with self.subTest(key=key):
                self.assertTrue(is_sensitive_key(key))

    def test_ordinary_keys(self):
        for key in ("username", "email", "first_name", "amount", "shipping_address", "spinner", "footprint",
                    "access_level", "refresh_rate", "pinned", "options", 1, None):
            with self.subTest(key=key):
                self.assertFalse(is_sensitive_key(key))

    def test_project_keys_from_settings(self):
        is_sensitive_key.cache_clear()
        self.addCleanup(is_sensitive_key.cache_clear)
        with mock.patch.object(utils, "EXTRA_SENSITIVE_KEYS", frozenset({"companyid"})):
            self.assertTrue(is_sensitive_key("company_id"))
            self.assertTrue(is_sensitive_key("Company-Id"))
            self.assertFalse(is_sensitive_key("company"))


class MaskDataTests(SimpleTestCase):

    def test_masks_nested_dicts_and_lists_without_changing_input(self):
        data = [{"password": "p", "items": [[{"token": "t", "name": "n"}]], "user": {"api_key": "k"}}]
        masked = mask_sensitive_data(data)

        self.assertEqual(masked, [{"password": MASK, "items": [[{"token": MASK, "name": "n"}]], "user": {"api_key": MASK}}])
        self.assertEqual(data[0]["password"], "p")

    def test_deep_nesting_is_cut_off(self):
        data = current = {}
        for _ in range(200):
            current["child"] = {}
            current = current["child"]

        masked = mask_sensitive_data(data)

        depth = 0
        while isinstance(masked, dict):
            masked, depth = masked["child"], depth + 1
        self.assertEqual(masked, TOO_DEEP)
        self.assertEqual(depth, utils.MAX_NESTING_DEPTH)

    def test_scalars_are_returned_as_is(self):
        for value in ("", "text", 1, None):
            self.assertEqual(mask_sensitive_data(value), value)


class MaskHeadersTests(SimpleTestCase):

    def test_mask_headers(self):
        masked = mask_headers({
            "AUTHORIZATION": "Bearer abc.def.ghi",
            "PROXY_AUTHORIZATION": "opaque",
            "COOKIE": "sessionid=s1; csrftoken=c1; theme=dark",
            "X_API_KEY": "k",
            "X_CSRFTOKEN": "c",
            "USER_AGENT": "agent",
            "X_FORWARDED_FOR": "1.2.3.4",
        })
        self.assertEqual(masked, {
            "AUTHORIZATION": f"Bearer {MASK}",
            "PROXY_AUTHORIZATION": MASK,
            "COOKIE": f"sessionid={MASK}; csrftoken={MASK}; theme={MASK}",
            "X_API_KEY": MASK,
            "X_CSRFTOKEN": MASK,
            "USER_AGENT": "agent",
            "X_FORWARDED_FOR": "1.2.3.4",
        })


class ClientIpTests(SimpleTestCase):

    def test_get_client_ip(self):
        # 9.9.9.9 is the real client, 6.6.6.6 is a value the client forged, 10.x / 172.x are proxies.
        cases = [
            ("no proxy", "9.9.9.9", None, None, "9.9.9.9"),
            ("no proxy, forged forwarded-for", "9.9.9.9", "6.6.6.6", None, "9.9.9.9"),
            ("no proxy, forged real-ip", "9.9.9.9", None, "6.6.6.6", "9.9.9.9"),
            ("no proxy, IPv4-mapped address", "::ffff:9.9.9.9", "6.6.6.6", None, "9.9.9.9"),
            ("one proxy", "10.0.0.2", "9.9.9.9", None, "9.9.9.9"),
            ("one proxy, forged value", "10.0.0.2", "6.6.6.6, 9.9.9.9", None, "9.9.9.9"),
            ("two proxies, forged value", "10.0.0.2", "6.6.6.6, 9.9.9.9, 172.16.0.5", None, "9.9.9.9"),
            ("proxy on the same host", "127.0.0.1", "9.9.9.9", None, "9.9.9.9"),
            ("proxy over a unix socket", "", "9.9.9.9", None, "9.9.9.9"),
            ("address with port", "10.0.0.2", "9.9.9.9:51234", None, "9.9.9.9"),
            ("IPv6 with port", "10.0.0.2", "[2620:fe::fe]:443", None, "2620:fe::fe"),
            ("client inside your network", "10.0.0.2", "192.168.1.20, 172.16.0.5", None, "192.168.1.20"),
            ("proxy sends only X-Real-IP", "10.0.0.2", None, "9.9.9.9", "9.9.9.9"),
            ("proxy sends nothing", "10.0.0.2", None, None, "10.0.0.2"),
            ("garbage headers", "10.0.0.2", "unknown, not-an-ip", "nope", "10.0.0.2"),
        ]
        for name, remote_addr, forwarded_for, real_ip, expected in cases:
            extra = {"REMOTE_ADDR": remote_addr}
            if forwarded_for is not None:
                extra["HTTP_X_FORWARDED_FOR"] = forwarded_for
            if real_ip is not None:
                extra["HTTP_X_REAL_IP"] = real_ip
            with self.subTest(name):
                self.assertEqual(get_client_ip(RequestFactory().get("/", **extra)), expected)

    def test_get_country_name(self):
        self.assertEqual(get_country_name("8.8.8.8"), "United States")
        for ip in ("", None, "not-an-ip", "10.0.0.1"):
            self.assertEqual(get_country_name(ip), "")


class MakeStorableTests(SimpleTestCase):

    def test_storable_documents_are_unchanged(self):
        document = {"body": {"a": 1}, "url_name": "x"}
        self.assertIs(make_storable(document), document)

    def test_unencodable_fields_become_text(self):
        for body in ({"a\x00b": 1}, {"n": 2 ** 70}):
            with self.subTest(body=body):
                document = {"url_name": "x", "body": body, "headers": {"USER_AGENT": "a"}}
                safe = make_storable(document)
                self.assertIsInstance(safe["body"], str)
                self.assertEqual(safe["headers"], {"USER_AGENT": "a"})
                self.assertEqual(safe["url_name"], "x")

    def test_oversized_fields_are_truncated(self):
        document = {"url_name": "x", "response": "x" * (17 * 1024 * 1024)}
        safe = make_storable(document)
        self.assertLess(len(safe["response"]), utils.FALLBACK_TEXT_LIMIT + 100)
        self.assertTrue(utils.is_storable(safe))
