"""Exercise shared login safeguards with synthetic credentials and browser controls."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from mymines.credentials import MyMinesCredential, MyMinesCredentialStore
from mymines.sign_in import KEEP_SIGNED_IN, MyMinesSignIn, select_keep_signed_in
from shared.credentials import CredentialStoreError


class MyMinesSignInTests(unittest.TestCase):
    def setUp(self):
        self.login = MyMinesCredential("synthetic.user", "synthetic-password")
        self.page = MagicMock()
        self.page.url = "https://my.mines.edu/idp/idx/challenge"
        self.page.get_by_role.return_value.count.return_value = 0
        self.page.locator.return_value.filter.return_value.count.return_value = 0
        self.sign_in = MyMinesSignIn(self.page, self.login)

    def test_missing_or_unavailable_credentials_leave_sign_in_manual(self):
        self.page.locator.return_value.count.return_value = 1
        with patch.object(MyMinesCredentialStore, "load", side_effect=[None, CredentialStoreError()]):
            for _ in range(2):
                sign_in = MyMinesSignIn.for_prompt(self.page)
                sign_in.advance()
                sign_in.advance()
        self.assertTrue(all(call.args == ("checkbox",) for call in self.page.get_by_role.call_args_list))

    def test_only_sign_in_persistence_is_selected_even_without_saved_credentials(self):
        box = self.page.get_by_role.return_value
        box.count.return_value = 1
        box.is_checked.side_effect = lambda **_: box.check.called
        sign_in = MyMinesSignIn(self.page, None)
        sign_in.advance()
        sign_in.advance()
        self.page.get_by_role.assert_called_with("checkbox", name=KEEP_SIGNED_IN)
        for name in ("Keep me signed in", "Keep me logged in", "Stay signed in"):
            self.assertRegex(name, KEEP_SIGNED_IN)
        for name in ("Remember username", "Trust this device", "Don't keep me signed in", "Send push"):
            self.assertNotRegex(name, KEEP_SIGNED_IN)
        box.check.assert_called_once()

    def test_styled_checkbox_uses_only_its_own_visible_label(self):
        box = self.page.get_by_role.return_value
        box.count.return_value = 0
        label = self.page.locator.return_value.filter.return_value
        label.count.return_value = 1
        label.evaluate.return_value = False
        select_keep_signed_in(self.page)
        label.click.assert_not_called()
        label.evaluate.return_value = True
        select_keep_signed_in(self.page)
        label.click.assert_called_once()
        box.check.assert_not_called()

    def test_ambiguous_missing_disabled_and_checked_options_are_untouched(self):
        box = self.page.get_by_role.return_value
        for count, enabled, checked in ((2, True, False), (0, True, False),
                                        (1, False, False), (1, True, True)):
            box.count.return_value = count
            box.is_enabled.return_value = enabled
            box.is_checked.return_value = checked
            select_keep_signed_in(self.page)
        box.check.assert_not_called()
        self.page.locator.return_value.filter.return_value.click.assert_not_called()

    def test_checkbox_disappearing_during_a_redirect_does_not_expose_browser_details(self):
        self.page.get_by_role.side_effect = PlaywrightError("sensitive redirect")
        with redirect_stdout(StringIO()) as output:
            MyMinesSignIn(self.page, None).advance()
        self.assertEqual(output.getvalue(), "")

    def test_redirect_while_selecting_checkbox_never_submits_on_another_site(self):
        field = self.page.locator.return_value
        field.count.return_value = 1
        button = self.page.get_by_role.return_value
        button.count.return_value = 1
        with patch("mymines.sign_in.select_keep_signed_in",
                   side_effect=lambda page: setattr(page, "url", "https://example.invalid/")):
            self.sign_in.advance()
        field.fill.assert_called_once_with(self.login.username)
        button.click.assert_not_called()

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
                self.page.get_by_role.assert_not_called()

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
        self.page.locator.side_effect = [identifier, password, MagicMock()]
        verify, prompt = MagicMock(), MagicMock()
        verify.count.return_value = 1
        prompt.count.return_value = 0
        self.page.get_by_role.side_effect = [MagicMock(), verify, prompt, self.page.get_by_role.return_value]
        self.sign_in.advance()
        password.fill.assert_not_called()
        verify.click.assert_not_called()
