import collections.abc
import ipaddress
import json
import logging
import os
import pathlib
import threading
from datetime import timedelta
from functools import lru_cache
from math import ceil

import bson
import maxminddb
from bson import ObjectId
from django.conf import settings
from django.core.paginator import Paginator
from django.urls import URLPattern, URLResolver
from django.utils import timezone
from django.utils.functional import cached_property
from pymongo import ASCENDING, DESCENDING, MongoClient

logger = logging.getLogger('error')

MASK = '***FILTERED***'

# Keys are compared case-insensitively and without "_" / "-", so "new_password", "NewPassword"
# and "X-Api-Key" are all caught. A key is masked if it contains one of these words...
SENSITIVE_KEY_PARTS = (
    'password', 'passwd', 'secret', 'token', 'apikey', 'accesskey', 'privatekey', 'authorization',
    'cookie', 'csrf', 'credential', 'cardnumber', 'creditcard',
)
# ...or is exactly one of these (they are too short to match as part of a longer key).
SENSITIVE_KEY_NAMES = {
    'access', 'refresh', 'auth', 'pin', 'pincode', 'cvv', 'cvv2', 'cvc', 'otp', 'otpcode', 'ssn',
    'sessionid', 'sessionkey',
}


def _normalize_key(key):
    return key.lower().replace('_', '').replace('-', '')


def _extra_sensitive_keys():
    keys = getattr(settings, 'DRF_ACTIVITY_TRACKER_EXCLUDE_KEYS', None)
    if not isinstance(keys, (list, tuple)):
        return frozenset()
    return frozenset(_normalize_key(key) for key in keys if isinstance(key, str))


EXTRA_SENSITIVE_KEYS = _extra_sensitive_keys()

# Deeper structures are cut off: they are rare, slow to walk and can't always be stored in MongoDB.
MAX_NESTING_DEPTH = 64
TOO_DEEP = '** Too deeply nested to log **'


def get_headers(request=None):
    """
        Function:       get_headers(self, request)
        Description:    To get all the headers from request
    """
    return {header[5:]: value for header, value in request.META.items() if header.startswith('HTTP_')}


def _parse_ip(value):
    """IP address from a header value such as '1.2.3.4', '1.2.3.4:5678' or '[2001:db8::1]:443', or None."""
    value = (value or '').strip().strip('"')
    if value.startswith('['):
        value = value[1:].split(']', 1)[0]
    elif value.count(':') == 1:  # IPv4 with a port
        value = value.split(':', 1)[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def get_client_ip(request):
    """
    Return the client's real IP address. Needs no configuration.

    * The connection came from a public address: that is the client. X-Forwarded-For and
      X-Real-IP are ignored, because anyone can send them.
    * The connection came from a private address (a reverse proxy or load balancer in your
      network, e.g. Nginx, AWS ALB, Kubernetes ingress): every proxy appends the address it
      received the request from to X-Forwarded-For, so the right-most public address in it is
      the client. Values a client forged are further left and are skipped.
    """
    remote_addr = request.META.get('REMOTE_ADDR') or ''
    remote_ip = _parse_ip(remote_addr)
    if remote_ip is not None and remote_ip.is_global:
        return str(remote_ip)

    hops = [_parse_ip(hop) for hop in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')]
    hops = [hop for hop in hops if hop is not None]
    for hop in reversed(hops):
        if hop.is_global:
            return str(hop)
    if hops:
        # Only private addresses: a request from inside your network. The left-most one is the client.
        return str(hops[0])

    # Some proxies are set up to send only X-Real-IP.
    real_ip = _parse_ip(request.META.get('HTTP_X_REAL_IP'))
    if real_ip is not None:
        return str(real_ip)
    return str(remote_ip) if remote_ip is not None else remote_addr


_geoip_reader = None
_geoip_reader_failed = False
_geoip_lock = threading.Lock()
GEOIP_DATABASE = pathlib.Path(__file__).parent / 'geo_databases' / 'GeoLite2-Country.mmdb'


def get_country_name(ip):
    """Country name (English) for ``ip`` from the bundled GeoLite2 database, or '' if unknown."""
    global _geoip_reader, _geoip_reader_failed
    if not ip or _geoip_reader_failed:
        return ''
    if _geoip_reader is None:
        with _geoip_lock:
            if _geoip_reader is None and not _geoip_reader_failed:
                try:
                    # Opened once and shared: the memory-mapped reader is safe to use from many threads.
                    _geoip_reader = maxminddb.open_database(str(GEOIP_DATABASE))
                except Exception as e:  # noqa: BLE001
                    _geoip_reader_failed = True
                    logger.error('DRF ACTIVITY TRACKER: could not open the GeoIP database (%s)', type(e).__name__)
                    return ''
    try:
        record = _geoip_reader.get(ip) or {}
        return record.get('country', {}).get('names', {}).get('en', '')
    except Exception:  # noqa: BLE001  (invalid IP, corrupt record)
        return ''


def get_raw_uri(request):
    """
    Replacement for ``HttpRequest.get_raw_uri()``, which was removed in Django 4.0.
    Like the original, it skips ALLOWED_HOSTS validation, so it may return an insecure URI.
    """
    return '{scheme}://{host}{path}'.format(
        scheme=request.scheme,
        host=request._get_raw_host(),
        path=request.get_full_path(),
    )


def is_activity_tracker_enabled():
    drf_activity_tracker_database = False
    if hasattr(settings, 'DRF_ACTIVITY_TRACKER_DATABASE'):
        drf_activity_tracker_database = settings.DRF_ACTIVITY_TRACKER_DATABASE

    drf_activity_tracker_signal = False
    if hasattr(settings, 'DRF_ACTIVITY_TRACKER_SIGNAL'):
        drf_activity_tracker_signal = settings.DRF_ACTIVITY_TRACKER_SIGNAL
    return drf_activity_tracker_database or drf_activity_tracker_signal


def database_log_enabled():
    drf_activity_tracker_database = False
    if hasattr(settings, 'DRF_ACTIVITY_TRACKER_DATABASE'):
        drf_activity_tracker_database = settings.DRF_ACTIVITY_TRACKER_DATABASE
    return drf_activity_tracker_database


@lru_cache(maxsize=4096)
def is_sensitive_key(key):
    if not isinstance(key, str):
        return False
    normalized = _normalize_key(key)
    return (normalized in SENSITIVE_KEY_NAMES
            or normalized in EXTRA_SENSITIVE_KEYS
            or any(part in normalized for part in SENSITIVE_KEY_PARTS))


def mask_sensitive_data(data, _depth=0):
    """
    Return a copy of ``data`` with the values of sensitive keys replaced by ``MASK``.
    Walks nested dicts and lists (including a list at the top level).
    """
    if isinstance(data, dict):
        if _depth >= MAX_NESTING_DEPTH:
            return TOO_DEEP
        return {key: MASK if is_sensitive_key(key) else mask_sensitive_data(value, _depth + 1)
                for key, value in data.items()}
    if isinstance(data, list):
        if _depth >= MAX_NESTING_DEPTH:
            return TOO_DEEP
        return [mask_sensitive_data(item, _depth + 1) for item in data]
    return data


def _mask_credentials(value):
    """'Bearer abc' -> 'Bearer ***FILTERED***' (the scheme stays readable)."""
    scheme, _, credentials = value.strip().partition(' ')
    return f'{scheme} {MASK}' if credentials else MASK


def _mask_cookies(value):
    """'a=1; sessionid=2' -> 'a=***FILTERED***; sessionid=***FILTERED***' (cookie names stay readable)."""
    masked = []
    for cookie in value.split(';'):
        name, has_value, _ = cookie.strip().partition('=')
        if name:
            masked.append(f'{name}={MASK}' if has_value else name)
    return '; '.join(masked)


def mask_headers(headers):
    """Mask credentials in request headers while keeping every header name."""
    masked = {}
    for name, value in headers.items():
        if not isinstance(value, str):
            masked[name] = value
        elif name in ('AUTHORIZATION', 'PROXY_AUTHORIZATION'):
            masked[name] = _mask_credentials(value)
        elif name == 'COOKIE':
            masked[name] = _mask_cookies(value)
        elif is_sensitive_key(name):
            masked[name] = MASK
        else:
            masked[name] = value
    return masked


# MongoDB refuses documents over 16 MiB; keep a margin for the BSON overhead.
MAX_DOCUMENT_SIZE = 16 * 1024 * 1024 - 64 * 1024
# Size of each user-supplied field after a document had to be converted to text.
FALLBACK_TEXT_LIMIT = 1024 * 1024
USER_SUPPLIED_FIELDS = ('body', 'response', 'headers')
NOT_STORABLE = '** Could not be stored in MongoDB **'


def is_storable(document):
    try:
        return len(bson.encode(document)) <= MAX_DOCUMENT_SIZE
    except Exception:  # noqa: BLE001  (InvalidDocument, OverflowError, RecursionError, ...)
        return False


def _as_text(value):
    try:
        text = json.dumps(value, ensure_ascii=True, default=str)
    except Exception:  # noqa: BLE001
        return NOT_STORABLE
    if len(text) > FALLBACK_TEXT_LIMIT:
        return text[:FALLBACK_TEXT_LIMIT] + '... (truncated)'
    return text


def make_storable(document):
    """
    Return a version of ``document`` that MongoDB accepts, or None.

    Request bodies, responses and headers come from the client, so they can contain things BSON
    can't encode (a NUL byte in a key, integers over 8 bytes, huge or deeply nested data). Those
    fields are converted to JSON text (or replaced by a marker) so the rest of the log is kept.
    Only used for documents that failed to insert, so normal logging pays nothing for it.
    """
    if is_storable(document):
        return document
    safe = dict(document)
    for field in USER_SUPPLIED_FIELDS:
        if field in safe:
            safe[field] = _as_text(safe[field])
            if is_storable(safe):
                return safe
    for field in USER_SUPPLIED_FIELDS:
        if field in safe:
            safe[field] = NOT_STORABLE
    return safe if is_storable(safe) else None


CREATED_TIME_INDEX = 'drf_activity_tracker_created_time'
# Every query of the package filters by exact values first and sorts by created_time (newest first),
# so each index lists the exact-match field followed by created_time.
INDEXES = (
    # Unfiltered lists (admin page, admin-history API) and date filters. Also the retention TTL index.
    (CREATED_TIME_INDEX, [('created_time', ASCENDING)]),
    # User history API, admin search by user id, admin-history API filtered by user.
    ('drf_activity_tracker_user_id', [('user_id', ASCENDING), ('created_time', DESCENDING)]),
    # Admin page and admin-history API filtered by URL name.
    ('drf_activity_tracker_url_name', [('url_name', ASCENDING), ('created_time', DESCENDING)]),
)


def get_retention_seconds():
    """
    Seconds to keep logs for (DRF_ACTIVITY_TRACKER_RETENTION_DAYS), None to keep them forever,
    or False if the setting is invalid.
    """
    days = getattr(settings, 'DRF_ACTIVITY_TRACKER_RETENTION_DAYS', None)
    if days is None:
        return None
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days <= 0:
        return False
    return max(1, int(days * 24 * 60 * 60))


def ensure_indexes(collection, retention_seconds):
    """
    Create the indexes listed in INDEXES, and make the created_time index delete logs older than
    ``retention_seconds`` (a TTL index), or keep them forever when it is None.

    Only the package's own indexes (named drf_activity_tracker_*) are changed. If the collection
    already has an index on the same fields under another name, that index is used and left alone.
    """
    existing = collection.index_information()
    names_by_keys = {tuple(info['key']): name for name, info in existing.items()}
    for name, keys in INDEXES:
        options = {}
        if name == CREATED_TIME_INDEX and retention_seconds is not None:
            options['expireAfterSeconds'] = retention_seconds

        current = existing.get(name)
        if current is not None:
            if current.get('expireAfterSeconds') == options.get('expireAfterSeconds'):
                continue
            collection.drop_index(name)  # retention was turned on, off or changed
        elif tuple(keys) in names_by_keys:
            if options:
                logger.warning('DRF ACTIVITY TRACKER: log retention is not applied because the collection already '
                               'has an index on created_time (%s). Drop it to let the package manage retention.',
                               names_by_keys[tuple(keys)])
            continue
        collection.create_index(keys, name=name, **options)


_mongo_client = None
_mongo_client_pid = None
_mongo_client_lock = threading.Lock()


def get_mongo_client():
    """
    Return one MongoClient per process. MongoClient is thread-safe and keeps its own
    connection pool, so it must be shared instead of being created for every query.
    It is re-created after a fork because MongoClient is not fork-safe.
    """
    global _mongo_client, _mongo_client_pid
    pid = os.getpid()
    if _mongo_client is None or _mongo_client_pid != pid:
        with _mongo_client_lock:
            if _mongo_client is None or _mongo_client_pid != pid:
                _mongo_client = MongoClient(settings.DRF_ACTIVITY_TRACKER_MONGO_CONNECTION,
                                            serverSelectionTimeoutMS=5000)
                _mongo_client_pid = pid
    return _mongo_client


class MongoConnection(object):
    def __init__(self):
        client = get_mongo_client()

        self.db = client[settings.DRF_ACTIVITY_TRACKER_MONGO_DB_NAME]
        self.collection = self.db[settings.DRF_ACTIVITY_TRACKER_MONGO_DB_COLLECTION_NAME]


class MyCollection(MongoConnection):

    def data_count(self, user_id=None, url_name=None, status_code=None, time_delta=None):
        filter_params = {}
        if user_id:
            filter_params.update({'user_id': user_id})
        if url_name:
            filter_params.update({'url_name': url_name})
        if status_code:
            filter_params.update({'status_code': {'$gte': status_code, '$lt': status_code + 100}})
        if time_delta:
            filter_params.update({'created_time': time_delta})
        if not filter_params:
            # Read from collection metadata instead of counting every log.
            return self.collection.estimated_document_count()
        return self.collection.count_documents(filter_params)

    # Only the fields the admin list page and the history APIs show are read, so listing logs
    # never loads full request/response bodies into memory.
    ADMIN_LIST_FIELDS = ['url_name', 'user_id', 'status_code', 'created_time', 'execution_time']
    API_LIST_FIELDS = ['url_name', 'user_id', 'created_time', 'client_ip_address']

    def save(self, obj_list):
        # Unordered: a document MongoDB rejects doesn't stop the others from being stored.
        self.collection.insert_many(obj_list, ordered=False)

    def list(self, user_id=None, url_name=None, status_code=None, time_delta=None, dataset_limit=0, skip=0):
        filter_params = {}
        if user_id:
            filter_params.update({'user_id': user_id})
        if time_delta:
            filter_params.update({'created_time': time_delta})
        if url_name:
            filter_params.update({'url_name': url_name})
        if status_code:
            filter_params.update({'status_code': {'$gte': status_code, '$lt': status_code + 100}})
        cursor = self.collection.find(filter_params, projection=self.ADMIN_LIST_FIELDS)
        return list(cursor.sort('created_time', -1).limit(dataset_limit).skip(skip))

    def api_list(self, user_id=None, time_delta=None, url_name=None):
        filter_params = {}
        limit = 1500
        api_limit = getattr(settings, 'DRF_ACTIVITI_API_LIMIT', None)
        if isinstance(api_limit, int) and not isinstance(api_limit, bool):
            limit = api_limit
        if user_id:
            filter_params.update({'user_id': user_id})

        if time_delta:
            filter_params.update({'created_time': time_delta})

        unnecessary_url_names = getattr(settings, 'DRF_ACTIVITI_API_UNNECESSARY_URL_NAME', None)
        if url_name:
            filter_params.update({'url_name': url_name})
        elif isinstance(unnecessary_url_names, list):
            filter_params.update({'url_name': {'$nin': unnecessary_url_names}})

        cursor = self.collection.find(filter_params, projection=self.API_LIST_FIELDS)
        return list(cursor.sort('created_time', -1).limit(limit))

    def detail(self, pk):
        try:
            pk = ObjectId(pk)
        except:
            return None
        return self.collection.find_one({'_id': pk})


def get_all_url_names(urlpatterns):
    """Recursively fetch URL names from urlpatterns."""
    url_names = []

    for pattern in urlpatterns:
        if isinstance(pattern, URLPattern):  # A single URL pattern
            if pattern.name:  # If the URL pattern has a name
                full_name = pattern.name
                url_names.append(full_name)
        elif isinstance(pattern, URLResolver):  # A nested URL resolver
            url_names.extend(get_all_url_names(pattern.url_patterns))
    url_names.sort()
    return url_names


class ParamsHandler:

    def __init__(self, request):
        self.params = request.GET

    def get_url_name(self):
        return self.params.get('url_name')

    def get_search_value(self):
        search_params = self.params.get('q')
        if search_params and search_params.isdigit():
            return int(search_params)

    def get_status(self):
        status_code = self.params.get('status')
        if status_code and status_code.isdigit():
            return int(status_code)

    def get_time_delta(self):
        now = timezone.now()
        # Day boundaries are taken in the project's TIME_ZONE (aware when USE_TZ=True).
        local_now = timezone.localtime(now) if timezone.is_aware(now) else now
        start_of_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return {
            'today': {'$lte': now, '$gte': start_of_today},
            'past_7_days': {'$lte': now, '$gte': start_of_today - timedelta(days=7)},
            'this_month': {'$lte': now, '$gte': start_of_today.replace(day=1)},
            'this_year': {'$lte': now, '$gte': start_of_today.replace(month=1, day=1)},
        }.get(self.params.get('created_time'))


class CustomPaginator(Paginator):
    ELLIPSIS = '…'

    def __init__(self, dataset, data_count, per_page, orphans=0,
                 allow_empty_first_page=True):
        # Django >= 5.0 reads attributes set here (e.g. error_messages) in validate_number().
        super().__init__(dataset, per_page, orphans=orphans, allow_empty_first_page=allow_empty_first_page)
        self.data_count = data_count
        self.dataset = dataset

    def page(self, number):
        """Return a Page object for the given 1-based page number."""
        number = self.validate_number(number)
        return self._get_page(self.dataset, number, self)

    @cached_property
    def count(self):
        return None

    @cached_property
    def num_pages(self):
        """Return the total number of pages."""
        if self.data_count == 0 and not self.allow_empty_first_page:
            return 0
        hits = max(1, self.data_count - self.orphans)
        return ceil(hits / self.per_page)

    def get_elided_page_range(self, number=1, *, on_each_side=3, on_ends=2):
        """
        Return a 1-based range of pages with some values elided.

        If the page range is larger than a given size, the whole range is not
        provided and a compact form is returned instead, e.g. for a paginator
        with 50 pages, if page 43 were the current page, the output, with the
        default arguments, would be:

            1, 2, …, 40, 41, 42, 43, 44, 45, 46, …, 49, 50.
        """
        number = self.validate_number(number)

        if self.num_pages <= (on_each_side + on_ends) * 2:
            yield from self.page_range
            return

        if number > (1 + on_each_side + on_ends) + 1:
            yield from range(1, on_ends + 1)
            yield self.ELLIPSIS
            yield from range(number - on_each_side, number + 1)
        else:
            yield from range(1, number + 1)

        if number < (self.num_pages - on_each_side - on_ends) - 1:
            yield from range(number + 1, number + on_each_side + 1)
            yield self.ELLIPSIS
            yield from range(self.num_pages - on_ends + 1, self.num_pages + 1)
        else:
            yield from range(number + 1, self.num_pages + 1)


class Page(collections.abc.Sequence):

    def __init__(self, dataset, number, paginator):
        self.dataset = dataset
        self.number = number
        self.paginator = paginator

    def __repr__(self):
        return '<Page %s of %s>' % (self.number, self.paginator.num_pages)

    def __len__(self):
        return len(self.dataset)

    def __getitem__(self, index):
        if not isinstance(index, (int, slice)):
            raise TypeError(
                'Page indices must be integers or slices, not %s.'
                % type(index).__name__
            )
        return self.dataset

    def has_next(self):
        return self.number < self.paginator.num_pages

    def has_previous(self):
        return self.number > 1

    def has_other_pages(self):
        return self.has_previous() or self.has_next()

    def next_page_number(self):
        return self.paginator.validate_number(self.number + 1)

    def previous_page_number(self):
        return self.paginator.validate_number(self.number - 1)

    def start_index(self):
        """
        Return the 1-based index of the first object on this page,
        relative to total objects in the paginator.
        """
        # Special case, return zero if no items.
        if self.paginator.count == 0:
            return 0
        return (self.paginator.per_page * (self.number - 1)) + 1

    def end_index(self):
        """
        Return the 1-based index of the last object on this page,
        relative to total objects found (hits).
        """
        # Special case for the last page because there can be orphans.
        if self.number == self.paginator.num_pages:
            return self.paginator.count
        return self.number * self.paginator.per_page


def create_time_delta_for_api(from_date, to_date):
    time_delta = None

    created_time_after = from_date
    created_time_before = to_date

    if created_time_after and created_time_before:
        time_delta = {'$gte': created_time_after, '$lte': created_time_before}

    if created_time_after and not created_time_before:
        time_delta = {'$gte': created_time_after}

    if created_time_before and not created_time_after:
        time_delta = {'$lte': created_time_before}

    return time_delta

