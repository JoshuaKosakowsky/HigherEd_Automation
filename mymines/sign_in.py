"""Handle the optional saved MyMines login in a single automation tab."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mymines.credentials import MyMinesCredential, MyMinesCredentialStore
from mymines.navigation import is_mines_page
from shared.credentials import CredentialStoreError

if TYPE_CHECKING:
    from playwright.sync_api import Page


IDENTIFIER = 'input[name="identifier"]'
PASSWORD = 'input[type="password"]'


class MyMinesSignIn:
    """Attempt each credential step once. Leave MFA and any recovery to the operator."""

    def __init__(self, page: Page, credential: MyMinesCredential | None) -> None:
        self._page = page
        self._credential = credential
        self._submitted_username = False

    @classmethod
    def for_prompt(cls, page: Page) -> MyMinesSignIn | None:
        """A signed-in dashboard can still be rendering. Only consult the vault for a login."""
        if not is_mines_page(page) or not page.locator(f"{IDENTIFIER}:visible, {PASSWORD}:visible").count():
            return None
        try:
            login = MyMinesCredentialStore().load()
        except CredentialStoreError:
            # The optional saved login must not block interactive authentication.
            login = None
        return cls(page, login)

    def advance(self) -> None:
        if self._credential is None:
            return
        from playwright.sync_api import Error as PlaywrightError

        try:
            if not self._submitted_username:
                self._submitted_username = submit_username(self._page, self._credential)
            if submit_password(self._page, self._credential, username_confirmed=self._submitted_username):
                self._credential = None
        except PlaywrightError:
            # A timed-out click may have submitted. Do not retry or log browser details.
            self._credential = None
            print("Finish MyMines sign-in manually in the browser.", flush=True)


def submit_username(page: Page, credential: MyMinesCredential) -> bool:
    if not is_mines_page(page):
        return False
    identifier = page.locator(IDENTIFIER)
    next_button = page.get_by_role("button", name="Next", exact=True)
    if identifier.count() != 1 or next_button.count() != 1 or not identifier.is_visible():
        return False
    if not is_mines_page(page):
        return False
    identifier.fill(credential.username)
    next_button.click(timeout=10_000)
    return True


def submit_password(
    page: Page, credential: MyMinesCredential, *, username_confirmed: bool = False,
) -> bool:
    if not is_mines_page(page):
        return False
    password = page.locator(PASSWORD)
    verify = page.get_by_role("button", name="Verify", exact=True)
    prompt = page.get_by_role("heading", name="Verify with your password", exact=True)
    if (
        password.count() != 1 or verify.count() != 1 or prompt.count() != 1
        or not password.is_visible() or not prompt.is_visible()
    ):
        return False
    if not username_confirmed:
        # Okta may remember the username and resume directly at the password
        # step. Only fill in that case when the displayed account matches.
        account = page.get_by_text(credential.username, exact=True)
        if account.count() != 1 or not account.is_visible():
            return False
    if not is_mines_page(page):
        return False
    password.fill(credential.password)
    verify.click(timeout=10_000)
    return True
