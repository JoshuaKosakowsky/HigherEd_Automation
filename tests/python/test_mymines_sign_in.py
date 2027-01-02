"""Exercise shared login safeguards with synthetic credentials and browser controls."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from mymines.credentials import MyMinesCredential, MyMinesCredentialStore
from mymines.sign_in import MyMinesSignIn
from shared.credentials import CredentialStoreError


class MyMinesSignInTests(unittest.TestCase):
    def setUp(self):
        self.login = MyMinesCredential("synthetic.user", "synthetic-password")
        self.page = MagicMock()
        self.page.url = "https://my.mines.edu/idp/idx/challenge"
        self.sign_in = MyMinesSignIn(self.page, self.login)

    def test_missing_or_unavailable_credentials_leave_sign_in_manual(self):
        self.page.locator.return_value.count.return_value = 1
        with patch.object(MyMinesCredentialStore, "load", side_effect=[None, CredentialStoreError()]):
            for _ in range(2):
                sign_in = MyMinesSignIn.for_prompt(self.page)
                sign_in.advance()
                sign_in.advance()
        self.page.get_by_role.assert_not_called()

    def test_an_existing_session_never_needs_the_vault_as_the_dashboard_loads(self):
        self.page.url = "https://my.mines.edu/app/UserHome"
        self.page.locator.return_value.count.return_value = 0
        with patch.object(MyMinesCredentialStore, "load") as read:
            self.assertIsNone(MyMinesSignIn.for_prompt(self.page))
            read.assert_not_called()

    def test_only_the_exact_https_mines_origin_can_receive_a_login(self):
        for url in ("http://my.mines.edu", "https://my.mines.edu:8443", "https://example@my.mines.edu",
                    "https://my.mines.edu.example", "https://experience-test.elluciancloud.com/comtemp"):
            with self.subTest(url=url):
                self.page.url = url
                self.sign_in.advance()
                self.page.locator.assert_not_called()

    def test_password_timeout_never_replays_a_possible_submission_or_logs_it(self):
        error = PlaywrightError(self.login.password)
        with (patch("mymines.sign_in.submit_username", return_value=True) as username,
              patch("mymines.sign_in.submit_password", side_effect=error) as password,
              redirect_stdout(StringIO()) as output):
            self.sign_in.advance()
            self.sign_in.advance()
        username.assert_called_once_with(self.page, self.login)
        password.assert_called_once_with(self.page, self.login, username_confirmed=True)
        self.assertNotIn(self.login.password, output.getvalue() + repr(self.sign_in))

    def test_an_mfa_challenge_does_not_submit_even_if_it_has_a_verify_button(self):
        identifier, password = MagicMock(), MagicMock()
        identifier.count.return_value = 0
        password.count.return_value = 1
        self.page.locator.side_effect = [identifier, password]
        verify, prompt = MagicMock(), MagicMock()
        verify.count.return_value = 1
        prompt.count.return_value = 0
        self.page.get_by_role.side_effect = [MagicMock(), verify, prompt]
        self.sign_in.advance()
        password.fill.assert_not_called()
        verify.click.assert_not_called()
