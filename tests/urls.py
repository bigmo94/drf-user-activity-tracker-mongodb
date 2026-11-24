from django.contrib import admin
from django.http import HttpResponse, JsonResponse
from django.urls import include, path
from django.views.decorators.csrf import csrf_exempt
from rest_framework.response import Response
from rest_framework.views import APIView


def ping(request):
    return JsonResponse({"ok": True})


@csrf_exempt
def echo(request):
    return JsonResponse({"received": True, "access": "secret-access-token"})


def not_json(request):
    return HttpResponse("not json", content_type="application/json")


class LoginView(APIView):
    """Returns an access token in the response body, like simplejwt's TokenObtainPairView."""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        return Response({"access": request.data["token"]})


urlpatterns = [
    path("admin/", admin.site.urls),
    path("ping/", ping, name="ping"),
    path("echo/", echo, name="echo"),
    path("public/", ping, name="public"),
    path("not-json/", not_json, name="not_json"),
    path("login/", LoginView.as_view(), name="login"),
    path("activity-logs/", include("drf_user_activity_tracker_mongodb.urls")),
]
