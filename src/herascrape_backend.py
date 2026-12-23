"""herascrape backend, shaped like HikerAPI's client so OsintgramService can use it as is.

Community-contributed and opt-in: INSTAGRAM_BACKEND=herascrape plus HERASCRAPE_API_KEY.
API docs: https://herascrape.com/docs
"""
import os
from typing import Any, Optional
from urllib.parse import quote

import httpx

from src.osint_service import OsintServiceError, PrivateProfileError

BASE_URL = "https://api.herascrape.com"
TIMEOUT_SECONDS = 60

# (command, parameter) -> choices the web UI should not offer on this backend.
UNSUPPORTED_CHOICES = {("search_hashtag", "sort"): {"recent"}}


class HerascrapeError(OsintServiceError):
    """herascrape refused the request."""

    def __init__(self, message: str, *, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class HerascrapeUnavailableError(OsintServiceError, httpx.NetworkError):
    """A 429 or 5xx. It is a NetworkError so that _CountingApiProxy retries it."""


def _error_from(response: httpx.Response) -> OsintServiceError:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}
    code = body.get("error_code") or "error"
    message = f"herascrape {response.status_code} {code}: {body.get('detail') or response.reason_phrase}"
    if response.status_code == 429 or response.status_code >= 500:
        return HerascrapeUnavailableError(message)
    if code == "private_account":
        return PrivateProfileError(message)
    return HerascrapeError(message, status_code=response.status_code)


def _next_cursor(page: dict) -> Optional[str]:
    return page.get("next_cursor") if page.get("has_more") else None


def _to_hiker_page(page: dict, *, key: str) -> dict:
    return {"response": {key: page["items"]}, "next_page_id": _next_cursor(page)}


class HerascrapeClient:
    """The subset of HikerAPI's client that OsintgramService calls."""

    def __init__(self, api_key: str, *, transport: Optional[httpx.BaseTransport] = None):
        self._http = httpx.Client(
            base_url=BASE_URL, headers={"X-Api-Key": api_key}, timeout=TIMEOUT_SECONDS, transport=transport
        )

    @classmethod
    def from_env(cls) -> "HerascrapeClient":
        api_key = (os.getenv("HERASCRAPE_API_KEY") or "").strip()
        if not api_key:
            raise OsintServiceError("herascrape selected but no key configured: set HERASCRAPE_API_KEY")
        return cls(api_key)

    def _get(self, path: str, **params: Optional[str]) -> Any:
        response = self._http.get(path, params={name: value for name, value in params.items() if value})
        if not response.is_success:
            raise _error_from(response)
        return response.json()["data"]

    # ---- profile ----

    def user_by_username_v2(self, username: str) -> dict:
        try:
            return {"user": self._get(f"/users/username/{quote(username, safe='')}")}
        except HerascrapeError as e:
            if e.status_code == 404:
                return {"detail": str(e)}
            raise

    def user_by_id_v2(self, pk) -> dict:
        # Failures are returned, not raised: the contact scans skip that account and carry on.
        try:
            return {"user": self._get(f"/users/{pk}")}
        except HerascrapeUnavailableError as e:
            return {"error": str(e)}
        except HerascrapeError as e:
            if e.status_code in (403, 404):
                return {"detail": str(e)}
            raise

    def user_about_gql(self, user_id) -> dict:
        about = self._get(f"/users/{user_id}/about")
        return {
            "is_verified": about.get("is_verified"),
            "country": about.get("country"),
            "date": about.get("date_joined"),
            "former_usernames": str(about.get("former_usernames_count") or ""),
        }

    def user_stories_v2(self, user_id) -> dict:
        return {"reel": {"items": self._get(f"/users/{user_id}/stories")["items"]}}

    def user_highlights_v2(self, user_id) -> dict:
        return {"response": {"tray": self._get(f"/users/{user_id}/highlights")["items"]}}

    def user_suggested_profiles_v2(self, user_id) -> dict:
        return {"users": self._get(f"/users/{user_id}/similar")["items"]}

    # ---- lists ----

    def user_medias_g2(self, user_id, next_page_id: Optional[str] = None) -> dict:
        return _to_hiker_page(self._get(f"/users/{user_id}/posts", flat="true", cursor=next_page_id), key="items")

    def user_tag_medias_v2(self, user_id, page_id: Optional[str] = None) -> dict:
        return _to_hiker_page(self._get(f"/users/{user_id}/tagged", cursor=page_id), key="items")

    def user_followers_g2(self, user_id, page_id: Optional[str] = None) -> dict:
        return _to_hiker_page(self._get(f"/users/{user_id}/followers", cursor=page_id), key="users")

    def user_following_g2(self, user_id, page_id: Optional[str] = None) -> dict:
        return _to_hiker_page(self._get(f"/users/{user_id}/following", cursor=page_id), key="users")

    def media_comments_v2(self, media_id, page_id: Optional[str] = None) -> dict:
        try:
            page = self._get(f"/posts/{media_id}/comments", min_id=page_id)
        except HerascrapeError as e:
            if e.status_code == 404:
                # The wording OsintgramService reads as "no comments here".
                raise RuntimeError(f"Entries not found: {e}") from e
            raise
        return {
            "response": {"comments": page["comments"]},
            "next_page_id": page.get("next_min_id") if page.get("has_more") else None,
        }

    # ---- searches ----

    def hashtag_medias_top_v2(self, name: str, page_id: Optional[str] = None) -> dict:
        page = _to_hiker_page(self._get(f"/hashtags/{quote(name, safe='')}/top", cursor=page_id), key="items")
        if not page["response"]["items"]:
            # A page can be empty and still carry a cursor: stop instead of paying for more of them.
            page["next_page_id"] = None
        return page

    def hashtag_medias_recent_v2(self, name: str, page_id: Optional[str] = None) -> dict:
        raise OsintServiceError(
            "Instagram removed the \"recent\" hashtag tab, so herascrape only offers the \"top\" sort.")

    def fbsearch_places_v2(self, query: str) -> dict:
        places = self._get("/search/places", query=query)["items"]
        return {"items": [{"location": {**place, "pk": place["external_id"]}} for place in places]}

    def location_medias_recent_chunk_v1(self, location_pk, max_id: Optional[str] = None) -> list:
        page = self._get(f"/locations/{location_pk}/recent", cursor=max_id)
        return [page["items"], _next_cursor(page)]

    def media_pk_from_url_v1(self, url: str) -> str:
        # OsintgramService decodes ordinary post URLs itself; only /share/ links get here.
        raise OsintServiceError("herascrape can't follow share links")
