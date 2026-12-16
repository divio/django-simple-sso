import datetime
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.hashers import is_password_usable
from django.contrib.auth.models import User
from django.http import HttpResponse, HttpResponseRedirect
from django.test.testcases import TestCase
from django.urls import reverse
from django.utils import timezone
from simple_sso.exceptions import WebserviceError
from simple_sso.sso_server.models import Consumer, Token
from simple_sso.utils import SyncConsumer, gen_secret_key
from tests.urls import test_client
from tests.utils.context_managers import SettingsOverride, UserLoginContext


class TestingConsumer(SyncConsumer):
    def __init__(self, test_client_, base_url, public_key, private_key):
        self.test_client = test_client_
        super(SyncConsumer, self).__init__(base_url, public_key, private_key)

    def build_url(self, path):
        return path

    def send_request(self, url, data, headers):
        headers = {
            "HTTP_%s" % header.upper().replace("-", "_"): value
            for header, value in headers.items()
        }
        response = self.test_client.post(
            url, data=data, content_type="application/json", **headers
        )
        self.raise_for_status(response.status_code, response.content)
        return response.content


class SimpleSSOTests(TestCase):
    urls = "simple_sso.test_urls"

    def setUp(self):
        import requests

        def get(url, params={}, headers={}, cookies=None, auth=None, **kwargs):
            return self.client.get(url, params)

        requests.get = get
        test_client.consumer = TestingConsumer(
            self.client,
            test_client.server_url,
            test_client.public_key,
            test_client.private_key,
        )

    def _get_consumer(self):
        return Consumer.objects.create(
            name="test",
            private_key=settings.SSO_PRIVATE_KEY,
            public_key=settings.SSO_PUBLIC_KEY,
        )

    def test_walkthrough(self):
        USERNAME = PASSWORD = "myuser"
        server_user = User.objects.create_user(USERNAME, "my@user.com", PASSWORD)
        self._get_consumer()
        # verify theres no tokens yet
        self.assertEqual(Token.objects.count(), 0)
        response = self.client.get(reverse("simple-sso-login"))
        # there should be a token now
        self.assertEqual(Token.objects.count(), 1)
        # this should be a HttpResponseRedirect
        self.assertEqual(response.status_code, HttpResponseRedirect.status_code)
        # check that it's the URL we expect
        url = urlparse(response["Location"])
        path = url.path
        self.assertEqual(path, reverse("simple-sso-authorize"))
        # follow that redirect
        response = self.client.get(response["Location"])
        # now we should have another redirect to the login
        self.assertEqual(
            response.status_code, HttpResponseRedirect.status_code, response.content
        )
        # check that the URL is correct
        url = urlparse(response["Location"])
        path = url.path
        self.assertEqual(path, reverse("login"))
        # follow that redirect
        login_url = response["Location"]
        response = self.client.get(login_url)
        # now we should have a 200
        self.assertEqual(response.status_code, HttpResponse.status_code)
        # and log in using the username/password from above
        response = self.client.post(
            login_url, {"username": USERNAME, "password": PASSWORD}
        )
        # now we should have a redirect back to the authorize view
        self.assertEqual(response.status_code, HttpResponseRedirect.status_code)
        # check that it's the URL we expect
        url = urlparse(response["Location"])
        path = url.path
        self.assertEqual(path, reverse("simple-sso-authorize"))
        # follow that redirect
        response = self.client.get(response["Location"])
        # this should again be a redirect
        self.assertEqual(response.status_code, HttpResponseRedirect.status_code)
        # this time back to the client app, confirm that!
        url = urlparse(response["Location"])
        path = url.path
        self.assertEqual(path, reverse("simple-sso-authenticate"))
        # follow it again
        response = self.client.get(response["Location"])
        # again a redirect! This time to /
        url = urlparse(response["Location"])
        path = url.path
        self.assertEqual(path, reverse("root"))
        # if we follow to root now, we should be logged in
        response = self.client.get(response["Location"])
        client_user = get_user(self.client)
        self.assertFalse(is_password_usable(client_user.password))
        self.assertTrue(is_password_usable(server_user.password))
        for key in ["username", "email", "first_name", "last_name"]:
            self.assertEqual(getattr(client_user, key), getattr(server_user, key))

    def test_user_already_logged_in(self):
        USERNAME = PASSWORD = "myuser"
        server_user = User.objects.create_user(USERNAME, "my@user.com", PASSWORD)
        self._get_consumer()
        with UserLoginContext(self, server_user):
            # try logging in and auto-follow all 302s
            self.client.get(reverse("simple-sso-login"), follow=True)
            # check the user
            client_user = get_user(self.client)
            self.assertFalse(is_password_usable(client_user.password))
            self.assertTrue(is_password_usable(server_user.password))
            for key in ["username", "email", "first_name", "last_name"]:
                self.assertEqual(getattr(client_user, key), getattr(server_user, key))

    def test_user_data_updated(self):
        """User data update test

        Tests whether sso server user data changes will be forwared to the client on the
        user's next login.

        """
        USERNAME = PASSWORD = "myuser"
        extra_data = {
            "first_name": "bob",
            "last_name": "bobster",
        }
        server_user = User.objects.create_user(
            USERNAME,
            "bob@bobster.org",
            PASSWORD,
            **extra_data,
        )
        self._get_consumer()

        with UserLoginContext(self, server_user):
            # First login
            # try logging in and auto-follow all 302s
            self.client.get(reverse("simple-sso-login"), follow=True)
            # check the user
            client_user = get_user(self.client)
            for key in ["username", "email", "first_name", "last_name"]:
                self.assertEqual(getattr(client_user, key), getattr(server_user, key))

        # User data changes
        server_user.first_name = "Alice"
        server_user.email = "alice@bobster.org"
        server_user.save()

        with UserLoginContext(self, server_user):
            # Second login
            self.client.get(reverse("simple-sso-login"), follow=True)
            client_user = get_user(self.client)
            for key in ["username", "email", "first_name", "last_name"]:
                self.assertEqual(getattr(client_user, key), getattr(server_user, key))

    def test_provider_empty_body(self):
        consumer = self._get_consumer()
        response = self.client.post(
            reverse("simple-sso-request-token"),
            data=b"",
            content_type="application/json",
            HTTP_X_SERVICES_PUBLIC_KEY=consumer.public_key,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content, b"Bad Signature")

    def _verify(self, token):
        return test_client.consumer.consume(
            reverse("simple-sso-verify"), {"access_token": token.access_token}
        )

    def _authorize(self, token):
        return self.client.get(
            reverse("simple-sso-authorize"), {"token": token.request_token}
        )

    def test_access_token_is_single_use(self):
        user = User.objects.create_user("alice", "alice@example.com", "alice")
        token = Token.objects.create(
            consumer=self._get_consumer(), redirect_to="/client/", user=user
        )
        self.assertEqual(self._verify(token)["username"], "alice")
        self.assertFalse(Token.objects.filter(pk=token.pk).exists())
        with self.assertRaises(WebserviceError):
            self._verify(token)

    def test_bound_request_token_cannot_be_rebound(self):
        alice = User.objects.create_user("alice", "alice@example.com", "alice")
        bob = User.objects.create_user("bob", "bob@example.com", "bob")
        token = Token.objects.create(
            consumer=self._get_consumer(), redirect_to="/client/"
        )
        with UserLoginContext(self, alice):
            self.assertEqual(self._authorize(token).status_code, 302)
        token.refresh_from_db()
        bound_at = token.timestamp
        for user in (bob, alice):
            with UserLoginContext(self, user):
                self.assertEqual(self._authorize(token).status_code, 403)
        token.refresh_from_db()
        self.assertEqual(token.user, alice)
        self.assertEqual(token.timestamp, bound_at)
        self.assertEqual(self._verify(token)["username"], "alice")

    def test_authorize_visit_does_not_extend_token(self):
        token = Token.objects.create(
            consumer=self._get_consumer(), redirect_to="/client/"
        )
        created_at = token.timestamp
        # anonymous visit: redirect to the login page
        self.assertEqual(self._authorize(token).status_code, 302)
        token.refresh_from_db()
        self.assertEqual(token.timestamp, created_at)

    def test_binding_restarts_timeout(self):
        user = User.objects.create_user("alice", "alice@example.com", "alice")
        token = Token.objects.create(
            consumer=self._get_consumer(),
            redirect_to="/client/",
            timestamp=timezone.now() - datetime.timedelta(minutes=4),
        )
        with UserLoginContext(self, user):
            self.assertEqual(self._authorize(token).status_code, 302)
        token.refresh_from_db()
        self.assertLess(timezone.now() - token.timestamp, datetime.timedelta(minutes=1))

    def test_access_token_timeout(self):
        user = User.objects.create_user("alice", "alice@example.com", "alice")
        consumer = self._get_consumer()
        for age, valid in ((1, True), (3, False)):
            token = Token.objects.create(
                consumer=consumer,
                redirect_to="/client/",
                user=user,
                timestamp=timezone.now() - datetime.timedelta(minutes=age),
            )
            if valid:
                self.assertEqual(self._verify(token)["username"], "alice")
            else:
                with self.assertRaises(WebserviceError):
                    self._verify(token)
            self.assertFalse(Token.objects.filter(pk=token.pk).exists())

    def test_custom_keygen(self):
        # WARNING: The following test uses a key generator function that is
        # highly insecure and should never under any circumstances be used in
        # a production enivornment
        with SettingsOverride(SIMPLE_SSO_KEYGENERATOR=lambda length: "test"):
            self.assertEqual(gen_secret_key(40), "test")
