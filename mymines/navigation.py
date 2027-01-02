"""Verify Mines sign-in and Trailhead destinations before interacting with them."""
from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.sync_api import Page


def is_mines_page(page: Page) -> bool:
    try:
        url = urlsplit(page.url)
        return (
            url.scheme == "https" and url.hostname == "my.mines.edu"
            and url.port in (None, 443) and url.username is None and url.password is None
        )
    except ValueError:
        return False


def is_mines_dashboard(page: Page) -> bool:
    return (
        is_mines_page(page)
        and urlsplit(page.url).path.startswith("/app/UserHome")
        and page.get_by_role("link", name="My Apps", exact=True).is_visible()
    )


def is_experience_page(page: Page, experience_url: str) -> bool:
    return is_portal_location(page.url, experience_url)


def is_portal_location(url: str, base_url: str) -> bool:
    """Match the HTTPS origin and a complete path segment, including child pages."""
    try:
        actual = urlsplit(url)
        expected = urlsplit(base_url)
        return (
            actual.scheme == expected.scheme == "https"
            and actual.hostname == expected.hostname
            and (actual.port or 443) == (expected.port or 443)
            and (
                actual.path.startswith(expected.path.rstrip("/") + "/")
                or actual.path.rstrip("/") == expected.path.rstrip("/")
            )
        )
    except ValueError:
        return False
