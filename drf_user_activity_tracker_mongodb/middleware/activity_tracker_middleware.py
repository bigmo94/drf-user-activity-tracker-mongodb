import json
import logging
import time

from django.conf import settings
from django.urls import Resolver404, resolve
from django.utils import timezone
from rest_framework.parsers import MultiPartParser

from drf_user_activity_tracker_mongodb import ACTIVITY_TRACKER_SIGNAL
from drf_user_activity_tracker_mongodb.start_logger_when_server_starts import LOGGER_THREAD
from drf_user_activity_tracker_mongodb.utils import (get_client_ip, get_country_name, get_headers, get_raw_uri,
                                                     mask_headers, mask_sensitive_data)

logger = logging.getLogger('error')

"""
File: activity_tracker_middleware.py
Class: ActivityTrackerMiddleware

Logging must never affect the project: every error raised while building a log is caught and
reported (without request data), and the response is always returned unchanged.
"""

DEFAULT_MAX_BODY_SIZE = 2621440  # 2.5 MiB, the same as Django's DATA_UPLOAD_MAX_MEMORY_SIZE default
JSON_CONTENT_TYPES = ('application/json', 'application/vnd.api+json')
STREAMING = '** Streaming **'
INVALID_JSON = '** Not valid JSON **'


def _too_large(size):
    return f'** Too large to log ({size} bytes) **'


def _decode_access_token(raw_token):
    """
    Validate a JWT with Simple JWT's own settings (signing/verifying key, algorithm, audience, issuer,
    leeway) and return its payload. Token types that can't authenticate a request, such as refresh
    tokens, are rejected.
    """
    from rest_framework_simplejwt.settings import api_settings
    from rest_framework_simplejwt.state import token_backend

    payload = token_backend.decode(raw_token, verify=True)
    token_type = payload.get(api_settings.TOKEN_TYPE_CLAIM)
    allowed_types = {getattr(token_class, 'token_type', None) for token_class in api_settings.AUTH_TOKEN_CLASSES}
    if token_type is not None and token_type not in allowed_types:
        raise ValueError('Token type cannot authenticate requests')
    return payload


class ActivityTrackerMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # One-time configuration and initialization.

        self.DRF_ACTIVITY_TRACKER_DATABASE = False
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_DATABASE'):
            self.DRF_ACTIVITY_TRACKER_DATABASE = settings.DRF_ACTIVITY_TRACKER_DATABASE

        self.DRF_ACTIVITY_TRACKER_SIGNAL = False
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_SIGNAL'):
            self.DRF_ACTIVITY_TRACKER_SIGNAL = settings.DRF_ACTIVITY_TRACKER_SIGNAL

        self.DRF_ACTIVITY_TRACKER_PATH_TYPE = 'ABSOLUTE'
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_PATH_TYPE'):
            if settings.DRF_ACTIVITY_TRACKER_PATH_TYPE in ['ABSOLUTE', 'RAW_URI', 'FULL_PATH']:
                self.DRF_ACTIVITY_TRACKER_PATH_TYPE = settings.DRF_ACTIVITY_TRACKER_PATH_TYPE

        self.DRF_ACTIVITY_TRACKER_SKIP_URL_NAME = ['user_history', 'admin_history']
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_SKIP_URL_NAME'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_SKIP_URL_NAME, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_SKIP_URL_NAME.extend(settings.DRF_ACTIVITY_TRACKER_SKIP_URL_NAME)

        self.DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME = []
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME.extend(settings.DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME)

        self.DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE = []
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE = settings.DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE

        self.DRF_ACTIVITY_TRACKER_METHODS = []
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_METHODS'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_METHODS, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_METHODS = settings.DRF_ACTIVITY_TRACKER_METHODS

        self.DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS = ['user_id']
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS.extend(settings.DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS)

        self.DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS = []
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS'):
            if isinstance(settings.DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS, (tuple, list)):
                self.DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS = settings.DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS

        # Request bodies and responses bigger than this (in bytes) are not parsed or stored. None: no limit.
        self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE = DEFAULT_MAX_BODY_SIZE
        if hasattr(settings, 'DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE'):
            max_size = settings.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE
            if max_size is None or (isinstance(max_size, int) and not isinstance(max_size, bool) and max_size > 0):
                self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE = max_size

    def __call__(self, request):
        # Run only if logger is enabled.
        if not (self.DRF_ACTIVITY_TRACKER_DATABASE or self.DRF_ACTIVITY_TRACKER_SIGNAL):
            return self.get_response(request)

        context = None
        try:
            context = self._before_view(request)
        except Exception as e:  # noqa: BLE001
            self._report(e)

        # Called exactly once and outside any try block: the view's own errors are not ours to handle.
        response = self.get_response(request)

        if context is not None:
            try:
                self._after_view(request, response, context)
            except Exception as e:  # noqa: BLE001
                self._report(e)
        return response

    @staticmethod
    def _report(error):
        logger.error('DRF ACTIVITY TRACKER: could not log a request (%s)', type(error).__name__)

    def _before_view(self, request):
        """Return what is needed to log this request after the view runs, or None to skip it."""
        method = request.method

        # Log only registered methods if available.
        if self.DRF_ACTIVITY_TRACKER_METHODS and method not in self.DRF_ACTIVITY_TRACKER_METHODS:
            return None

        try:
            match = resolve(request.path_info, getattr(request, 'urlconf', None))
        except Resolver404:
            return None
        url_name, namespace = match.url_name, match.namespace

        # Always skip Admin panel, skipped url names and skipped namespaces (entire apps).
        if (namespace == 'admin' or url_name in self.DRF_ACTIVITY_TRACKER_SKIP_URL_NAME
                or namespace in self.DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE):
            return None

        return {
            'start_time': time.time(),
            'url_name': url_name,
            'method': method,
            'request_data': self._read_request_data(request),
        }

    def _read_request_data(self, request):
        content_type = request.content_type or ''
        is_json = any(json_type in content_type for json_type in JSON_CONTENT_TYPES)
        is_multipart = content_type == 'multipart/form-data'
        if not (is_json or is_multipart):
            return ''

        try:
            size = int(request.META.get('CONTENT_LENGTH') or 0)
        except ValueError:
            return ''
        if self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE is not None and size > self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE:
            return _too_large(size)

        try:
            if not request.body:
                return ''
            if is_json:
                return json.loads(request.body)
            parsed = MultiPartParser().parse(stream=request._stream, media_type=request.META['CONTENT_TYPE'],
                                             parser_context={'request': request})
            return dict(parsed.data)
        except Exception:  # noqa: BLE001  (invalid JSON, body already consumed, ...)
            return ''

    def _read_response_body(self, response):
        if getattr(response, 'streaming', False):
            return STREAMING
        content = response.content
        if self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE is not None and len(content) > self.DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE:
            return _too_large(len(content))
        try:
            return json.loads(content)
        except ValueError:
            return INVALID_JSON

    def _get_token_payload(self, request, response, url_name):
        """The token payload keys to store, or None if the request should not be logged."""
        header_token = request.META.get('HTTP_AUTHORIZATION')
        if header_token:
            parts = header_token.split()
            if len(parts) < 2:
                return None
            try:
                token_payload = _decode_access_token(parts[1])
            except Exception:  # noqa: BLE001  (invalid, expired or not a JWT)
                return None

        elif hasattr(response, 'data') and isinstance(response.data, dict) and response.data.get('access'):
            try:
                token_payload = _decode_access_token(response.data.get('access'))
            except Exception:  # noqa: BLE001
                return None

        elif url_name in self.DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME:
            token_payload = {}
        else:
            return None

        payload_data = {key: token_payload.get(key) for key in self.DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS}

        # simplejwt >= 5.5.1 puts the user id claim in the token as a string. Store numeric ids
        # as int so lookups by request.user.id (history APIs, admin search) keep matching.
        user_id = payload_data.get('user_id')
        if isinstance(user_id, str) and user_id.isdigit():
            payload_data['user_id'] = int(user_id)
        return payload_data

    def _after_view(self, request, response, context):
        # Only JSON responses are logged.
        if response.get('content-type') not in JSON_CONTENT_TYPES:
            return

        payload_data = self._get_token_payload(request, response, context['url_name'])
        if payload_data is None:
            return

        if self.DRF_ACTIVITY_TRACKER_PATH_TYPE == 'FULL_PATH':
            api = request.get_full_path()
        elif self.DRF_ACTIVITY_TRACKER_PATH_TYPE == 'RAW_URI':
            api = get_raw_uri(request)
        else:
            api = request.build_absolute_uri()

        ip = get_client_ip(request)

        data = dict(
            url_name=context['url_name'],
            url_path=request.path,
            api=api,
            headers=mask_headers(get_headers(request=request)),
            body=mask_sensitive_data(context['request_data']),
            method=context['method'],
            client_ip_address=ip,
            response=mask_sensitive_data(self._read_response_body(response)),
            status_code=response.status_code,
            execution_time=time.time() - context['start_time'],
            created_time=timezone.now(),
            country=get_country_name(ip),
        )
        data.update(payload_data)
        for must_remove_data in self.DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS:
            data.pop(must_remove_data, None)

        if self.DRF_ACTIVITY_TRACKER_DATABASE and LOGGER_THREAD:
            LOGGER_THREAD.put_log_data(data=data)
        if self.DRF_ACTIVITY_TRACKER_SIGNAL:
            self._send_signal(data)

    @staticmethod
    def _send_signal(data):
        # Each listener runs on its own: one failing listener neither breaks the request nor the others.
        for listener in tuple(ACTIVITY_TRACKER_SIGNAL.listen):
            try:
                listener(**data)
            except Exception:  # noqa: BLE001
                logger.error('DRF ACTIVITY TRACKER: signal listener %s failed',
                             getattr(listener, '__qualname__', repr(listener)), exc_info=True)
