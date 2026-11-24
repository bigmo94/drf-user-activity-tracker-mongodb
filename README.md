# DRF User Activity Tracker Mongodb
## _Log All User Activities_

![version](https://img.shields.io/badge/version-1.5.0-blue.svg)
[![Open Source](https://badges.frapsoft.com/os/v1/open-source.svg?v=103)](https://opensource.org/)
<a href="https://github.com/bigmo94/drf-user-activity-tracker-mongodb"><img src="https://img.shields.io/badge/GitHub-100000?style=for-the-badge&logo=github&logoColor=white" alt="GitHub"/></a>

> [!WARNING]  
> You must update to the latest version.

An API Logger of User Activity for your Django Rest Framework project.

It logs all the API information for content type "application/json" in mongo database.

Note: It logs just API information for registered user. (Anonymous User Activities are ignored. But It's possible to log api without user id by add their url names in DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME attribute in settings.py) 

1. User_ID
2. URL_PATH
3. URL_NAME
4. Request Body
5. Request Headers
6. Request Method
7. API Response
8. Status Code
9. API Call Time
10. Server Execution Time
11. Client IP Address
12. Client Country Name

You can log API information into the database or listen to the logger signals for different use-cases, or you can do both.

* Logs are saved to MongoDB by a background thread, so logging doesn't slow down your API responses.
* Logging never breaks your project: if anything goes wrong while building or saving a log, the error is written to the `error` logger (without the log's content) and the response is returned unchanged.

## Requirements
* Python 3.11 - 3.14
* Django 5.2, 6.0 or 6.1
* Django Rest Framework 3.18.2+
* Simple JWT 5.5.1+
* PyMongo 4.18.3+ (MongoDB server 4.4 or newer)
* maxminddb 2.5+ (reads the bundled GeoLite2 country database)

Everything except Python is installed automatically with the package.

> [!NOTE]
> Django 2 is no longer supported. Version 1.5.0 requires Django 5.2 or newer, Python 3.11 or newer and MongoDB 4.4 or newer.
> If your project still runs Django 2, 3, 4, 5.0 or 5.1, Python 3.8 - 3.10 or an older MongoDB server, stay on version 1.4.7:
> `pip install "drf-user-activity-tracker-mongodb<1.5"`

## Installation

Install or add drf-user-activity-tracker.
```shell script
pip install drf-user-activity-tracker-mongodb
```

Add in INSTALLED_APPS
```python
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'drf_user_activity_tracker_mongodb',  #  Add here
]
```

Add in MIDDLEWARE
```python
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',

    'drf_user_activity_tracker_mongodb.middleware.activity_tracker_middleware.ActivityTrackerMiddleware', # Add here
]
```

#### * Add these lines in Django settings file.
Note: `The user_id must be in the access token's payload. and 'access' key must be in login response data.`
Tokens are validated with your Simple JWT settings (`SIMPLE_JWT` signing key, algorithm, audience, ...). Refresh tokens and invalid or expired tokens are not used to identify the user.
## Store logs into the database
Log every request into the database.
```python
DRF_ACTIVITY_TRACKER_DATABASE = True  # Default to False
```

* Logs will be available in Django Admin Panel for staff users who have the `Can view activity log` permission (superusers always have it).

* The search bar searches by user ID.


Note: You don't need to migrate if you don't want use history api'.

## Set Mongodb settings
Specify the mongodb config:
```
DRF_ACTIVITY_TRACKER_MONGO_DB_NAME = 'database_name'
DRF_ACTIVITY_TRACKER_MONGO_DB_COLLECTION_NAME = 'collection_name'
DRF_ACTIVITY_TRACKER_MONGO_CONNECTION = 'mongodb://{username}:{password}@{host}'
```
## Limit rows of django admin per page
Add this line to settings.py:
```
DRF_ACTIVITY_TRACKER_DJANGO_ADMIN_LIMIT = 50 , # Default is 50
```
## To listen for the logger signals.
Listen to the signal as soon as any API is called. So you can log the API data into a file or for different use-cases.
```python
DRF_ACTIVITY_TRACKER_SIGNAL = True  # Default to False
```
Example code to listen to the API Logger Signal.
```python
"""
Import ACTIVITY_TRACKER_SIGNAL
"""
from drf_user_activity_tracker_mongodb import ACTIVITY_TRACKER_SIGNAL


"""
Create a function that is going to listen to the API logger signals.
"""
def listener_one(**kwargs):
    print(kwargs)

def listener_two(**kwargs):
    print(kwargs)

"""
It will listen to all the API logs whenever an API is called.
You can also listen signals in multiple functions.
"""
ACTIVITY_TRACKER_SIGNAL.listen += listener_one
ACTIVITY_TRACKER_SIGNAL.listen += listener_two

"""
Unsubscribe to signals.
"""

ACTIVITY_TRACKER_SIGNAL.listen -= listener_one
```

### Queue

DRF ACTIVITY TRACKER holds logs in an in-memory queue and a background thread inserts them into the database: as soon as `DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE` logs are waiting, or when the interval below ends. Requests never wait for MongoDB.

Specify the queue size.
```python
DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE = 50  # Default to 50 if not specified.
```

* Every worker process saves its own logs, so it works with servers that load the app before forking workers (`gunicorn --preload`, uWSGI) as well as with ASGI servers.
* Logs still waiting when a worker stops (a deploy, `--max-requests` restarts, SIGTERM) are saved before it exits, taking at most a few seconds.
* If MongoDB is unreachable or too slow, logs are kept in memory and retried. To protect memory, at most `max(20 * DRF_ACTIVITY_TRACKER_QUEUE_MAX_SIZE, 1000)` logs are kept; after that new logs are dropped and a warning is logged.
* A log MongoDB can't store as-is (for example a request body with a NUL byte in a key, or a document over 16 MB) is saved with its body, response and headers converted to text, so it never causes other logs to be lost.

### Interval

DRF ACTIVITY TRACKER also waits for a period of time. If queue is not full and there are some logs to be inserted, it inserts after interval ends.

Specify an interval (In Seconds).
```python
DRF_ACTIVITY_TRACKER_INTERVAL = 10  # In Seconds, Default to 10 seconds if not specified.
```

### Delete old logs (optional)
By default logs are kept forever. Set `DRF_ACTIVITY_TRACKER_RETENTION_DAYS` to have MongoDB delete logs older than that many days.
```python
DRF_ACTIVITY_TRACKER_RETENTION_DAYS = 90  # Default to None (keep logs forever).
```
It works by making the package's `created_time` index (see [Indexes](#indexes)) a MongoDB TTL index. Changing the value updates it and removing the setting stops the deletion; your other indexes are not touched.
Note: When you enable it, existing logs older than the retention period are deleted too. MongoDB removes expired logs in the background, about once a minute.

### Indexes
The package creates the indexes its admin pages and history APIs need, so they stay fast as logs grow. They are created once per process by a background thread, which never delays saving logs or your requests.

| Index name | Fields | Used by |
| --- | --- | --- |
| `drf_activity_tracker_created_time` | `created_time` | Newest-first lists without filters, date filters, retention |
| `drf_activity_tracker_user_id` | `user_id`, `created_time` (descending) | User history API, admin search by user ID, admin-history API filtered by user |
| `drf_activity_tracker_url_name` | `url_name`, `created_time` (descending) | Admin page and admin-history API filtered by URL name |

* Only these three indexes are ever changed by the package. If your collection already has an index on the same fields under another name, it is used instead and left alone.
* The first time, building them on a large existing collection can take a while. MongoDB builds them without blocking reads and writes.
* The MongoDB user needs the `createIndex` privilege. If it is missing, an error is logged once and logging keeps working; you or your DBA can create the indexes by hand in `mongosh`:
```javascript
db.<collection_name>.createIndex({created_time: 1}, {name: "drf_activity_tracker_created_time"})
db.<collection_name>.createIndex({user_id: 1, created_time: -1}, {name: "drf_activity_tracker_user_id"})
db.<collection_name>.createIndex({url_name: 1, created_time: -1}, {name: "drf_activity_tracker_url_name"})
```

### Maximum body size
Request bodies and responses larger than `DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE` (in bytes) are not parsed or stored, so very large payloads can't slow down your API. The log keeps a note with the size instead.
```python
DRF_ACTIVITY_TRACKER_MAX_BODY_SIZE = 2621440  # Default to 2.5 MB. None: no limit.
```
Note: The API call time (created_time) is a timezone aware datetime object. It is actual time of API call irrespective of interval value or queue size.
### Skip namespace
You can skip the entire app to be logged into the database by specifying namespace of the app as list.
```python
DRF_ACTIVITY_TRACKER_SKIP_NAMESPACE = ['APP_NAMESPACE1', 'APP_NAMESPACE2']
```

### Skip URL Name
You can also skip any API to be logged by using url_name of the API.
```python
DRF_ACTIVITY_TRACKER_SKIP_URL_NAME = ['url_name1', 'url_name2']
```

### DON'T Skip URL Name
You can also set `DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME` in settings.py to logs api that does not have a user id.
```python
DRF_ACTIVITY_TRACKER_DONT_SKIP_URL_NAME = ['url_name1', 'url_name2']
```

Note: It does not log Django Admin Panel API calls and history logs list API calls.

### Don't Log Some Data
To prevent certain keys from being logged in your database, you can specify those keys in the `DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS` within the settings.py file.
```python
DRF_ACTIVITY_TRACKER_REMOVE_DATA_KEYS = ['country']
```


### Hide Sensitive Data From Logs
Sensitive values are replaced with `***FILTERED***` before a log is stored or sent to signal listeners. Keys are matched in the request body, the response and the request headers, at any depth (including inside lists), ignoring upper/lower case, `_` and `-`.

By default a key is masked when it:
* contains `password`, `passwd`, `secret`, `token`, `apikey`, `accesskey`, `privatekey`, `authorization`, `cookie`, `csrf`, `credential`, `cardnumber` or `creditcard` (so `new_password`, `X-Api-Key` and `client_secret` are masked), or
* is exactly `access`, `refresh`, `auth`, `pin`, `pincode`, `cvv`, `cvv2`, `cvc`, `otp`, `otpcode`, `ssn`, `sessionid` or `sessionkey`.

Headers keep their names so you can still see which credentials were sent: `Authorization: Bearer ***FILTERED***`, `Cookie: sessionid=***FILTERED***; csrftoken=***FILTERED***`.

Add your own keys with `DRF_ACTIVITY_TRACKER_EXCLUDE_KEYS`; they are matched the same way (case-insensitive, ignoring `_` and `-`).
```python
DRF_ACTIVITY_TRACKER_EXCLUDE_KEYS = ['national_id', 'iban']
```
Note: Query strings are logged as-is (in `api`). Don't send secrets in query parameters.

### Want to log only selected request methods? (Optional)
You can log only selected methods by specifying `DRF_ACTIVITY_TRACKER_METHODS` in settings.py.
```python
DRF_ACTIVITY_TRACKER_METHODS = ['GET', 'POST', 'DELETE', 'PUT']  # Default to empty list (Log all the requests).
```

### Want to log token's payload keys?
If you add some keys to payload of token, and you want to log these keys into db, you can do this by setting `DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS` in settings.py.
Note: the user_id is logged by default, and you don't need to add this key.
```python
# Example
token_payload = {
  "token_type": "access",
  "exp": 1313131313,
  "jti": "32b32caa7c4c04d3ab7050175e54680d1",
  "user_id": 13,
  "protect_key": "13CC13DSF424FSF",
  "company_id": "13"
}
DRF_ACTIVITY_TRACKER_TOKEN_PAYLOAD_KEYS = ['company_id', 'protect_key']
```

### Client IP address
The client's real IP address (and its country) is detected automatically; there is nothing to configure.
* If the request comes straight from a public address, that address is logged. `X-Forwarded-For` and `X-Real-IP` are ignored because clients can send any value in them.
* If the request comes through a reverse proxy or load balancer in your network (Nginx, AWS ALB, Kubernetes ingress, Docker, ...), the right-most public address in `X-Forwarded-For` is logged. Your proxy adds the real client address there, so values a client forges are skipped.

Note: Behind a CDN (for example Cloudflare), the CDN's address is logged instead of the client's, because the CDN is the last public address your servers see.

### API with or without Host
You can specify an endpoint of API should have absolute URI or not by setting this variable in DRF settings.py file.
```python
DRF_ACTIVITY_TRACKER_PATH_TYPE = 'ABSOLUTE'  # Default to ABSOLUTE if not specified
# Possible values are ABSOLUTE, FULL_PATH or RAW_URI
```

Considering we are accessing the following URL: http://127.0.0.1:8000/api/v1/?page=123
DRF_ACTIVITY_TRACKER_PATH_TYPE possible values are:
1. ABSOLUTE (Default) :   

    Function used ```request.build_absolute_uri()```
    
    Output: ```http://127.0.0.1:8000/api/v1/?page=123```
    
2. FULL_PATH

    Function used ```request.get_full_path()```
    
    Output: ```/api/v1/?page=123```
    
3. RAW_URI

    Same as Django's old ```request.get_raw_uri()``` (removed in Django 4.0); this package ships its own implementation.
    
    Output: ```http://127.0.0.1:8000/api/v1/?page=123```
    
    Note: Similar to ABSOLUTE but skip allowed hosts protection, so may return an insecure URI.



### API Call For History Of Activities By Users Or Admin 

Add in your_project_root/project_name/urls.py
```
urlpatterns = [
    path('service_admin_zone/', admin.site.urls),
    path('activity-logs/', include('drf_user_activity_tracker_mongodb.urls')),
]
```
##### Access to this API by following URL:
{{ your_base_url }}/activity-logs/user-history/
{{ your_base_url }}/activity-logs/admin-history/

`for calling admin history api; you must have 'can view avtivity log' permission. or add DRF_ACTIVITY_TRACKER_PERMISSION in settings.py and add your permission in a string format.`
```
DRF_ACTIVITY_TRACKER_PERMISSION = 'customers.can_view_logs'
```
##### The response includes these:

1. id
2. event_name
3. client_ip_address
4. created_time


##### available query param filters
* created_time_after
* created_time_before
* limit
* offset

#### Set event names

By default event name is url_name. You can also change the event name by specifying `DRF_ACTIVITY_TRACKER_EVENT_NAME` in settings.py.
you can run this command to get dictionary of all urls name:
```
python manage.py get_url_names
```
and then copy the dictionary to settings.py:
```python
DRF_ACTIVITY_TRACKER_EVENT_NAME = {
        'user_register': 'Registeration',
        'orders-redeem': 'Redeem Card',
}
DRF_ACTIVITI_API_LIMIT = 100  # max number of results the history APIs return, default is 1500.
```
#### Prevent user to see some activities in history endpoint
By default all activities are shown in user history endpoint. you can add specific url name that you don't want to show to the user in `DRF_ACTIVITI_API_UNNECESSARY_URL_NAME` attribute in settings.py and then the user can not be able to see them. 
Note: This attribute must be a list.

## Running the tests
The tests use [mongomock](https://github.com/mongomock/mongomock), so no MongoDB server is needed.
```shell script
pip install -e ".[test]"
python runtests.py
```
