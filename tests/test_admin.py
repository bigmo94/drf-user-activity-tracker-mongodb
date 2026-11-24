from django.contrib.auth.models import Permission

from tests.base import MongoTestCase, User

CHANGELIST = "/admin/drf_user_activity_tracker_mongodb/activitylog/"


class ActivityLogAdminTests(MongoTestCase):

    def setUp(self):
        super().setUp()
        self.superuser = User.objects.create_superuser("root", "root@example.com", "pw")
        for i in range(5):
            self.add_log(user_id=i + 1)

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(CHANGELIST)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/admin/login/"))

    def test_staff_without_permission_is_denied(self):
        staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(CHANGELIST).status_code, 403)

    def test_staff_with_view_permission_sees_logs(self):
        staff = User.objects.create_user("viewer", password="pw", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_activitylog"))
        self.client.force_login(staff)

        response = self.client.get(CHANGELIST)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="result_list"')
        self.assertEqual(len(response.context["dataset"]), 2)

    def test_pagination(self):
        self.client.force_login(self.superuser)

        response = self.client.get(CHANGELIST + "?page=2")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_object"].number, 2)
        self.assertEqual(response.context["page_object"].paginator.num_pages, 3)
        self.assertContains(response, 'class="this-page">2<')

    def test_out_of_range_page_shows_last_page(self):
        self.client.force_login(self.superuser)

        response = self.client.get(CHANGELIST + "?page=99")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_object"].number, 3)
        self.assertEqual(len(response.context["dataset"]), 1)

    def test_page_zero_shows_first_page(self):
        self.client.force_login(self.superuser)

        response = self.client.get(CHANGELIST + "?page=0")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_object"].number, 1)
        self.assertEqual(len(response.context["dataset"]), 2)

    def test_filters(self):
        self.add_log(url_name="orders", status_code=404, user_id=42)
        self.add_log(url_name="old", days_ago=400)
        self.client.force_login(self.superuser)

        cases = {
            "?status=400": 1,
            "?url_name=orders": 1,
            "?q=42": 1,
            "?created_time=today": 6,
            "?created_time=past_7_days": 6,
            "?created_time=this_year": 6,
            "": 7,
        }
        for query, count in cases.items():
            with self.subTest(query=query):
                response = self.client.get(CHANGELIST + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["count"], count)

    def test_filter_links_reset_the_page(self):
        self.client.force_login(self.superuser)

        response = self.client.get(CHANGELIST + "?page=2&status=200")

        self.assertContains(response, 'href="?&status=400"')
        self.assertNotContains(response, "page=2&status=400")

    def test_detail_view(self):
        log_id = self.add_log(url_path="/detail-check/")
        self.client.force_login(self.superuser)

        response = self.client.get(f"{CHANGELIST}{log_id}/change/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/detail-check/")

    def test_detail_view_with_unknown_id_redirects(self):
        self.client.force_login(self.superuser)

        response = self.client.get(f"{CHANGELIST}not-an-id/change/")

        self.assertRedirects(response, "/admin/")

    def test_admin_index_links_to_logs(self):
        self.client.force_login(self.superuser)

        response = self.client.get("/admin/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, CHANGELIST)
