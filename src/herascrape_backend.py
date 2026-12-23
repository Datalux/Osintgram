"""herascrape backend, shaped like HikerAPI's client so OsintgramService can use it as is.

Community-contributed and opt-in: INSTAGRAM_BACKEND=herascrape plus HERASCRAPE_API_KEY.
API docs: https://herascrape.com/docs
"""
import os
import re
from typing import Any, Optional
from urllib.parse import quote

import httpx

from src.osint_service import OsintServiceError, PrivateProfileError

BASE_URL = "https://api.herascrape.com"
TIMEOUT_SECONDS = 60
USERNAME = re.compile(r"[A-Za-z0-9_.]{1,30}")

# (command, parameter) -> choices the web UI should not offer on this backend.
UNSUPPORTED_CHOICES = {("search_hashtag", "sort"): {"recent"}}


class HerascrapeError(OsintServiceError):
    """herascrape refused the request."""


class HerascrapeNotFoundError(HerascrapeError):
    """The account or post is gone or region-blocked."""


class HerascrapeUnavailableError(OsintServiceError, httpx.NetworkError):
    """A 429, a 5xx or no answer. It is a NetworkError so that _CountingApiProxy retries it."""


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
    if response.status_code == 404 or code == "geoblock_required":
        return HerascrapeNotFoundError(message)
    return HerascrapeError(message)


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
        try:
            response = self._http.get(path, params={name: value for name, value in params.items() if value})
        except httpx.TransportError as e:
            raise HerascrapeUnavailableError(f"herascrape temporarily unreachable: {type(e).__name__}") from e
        if not response.is_success:
            raise _error_from(response)
        return response.json()["data"]

    def _get_user_list(self, path: str, *, key: str, cursor: Optional[str], **params: str) -> dict:
        try:
            page = self._get(path, cursor=cursor, **params)
        except OsintServiceError as e:
            if not cursor:
                raise
            return {"error": str(e)}  # returned, not raised, so the pages already fetched are kept
        if page.get("list_hidden"):
            raise OsintServiceError("This account hides this list.")
        return _to_hiker_page(page, key=key)

    # ---- profile ----

    def user_by_username_v2(self, username: str) -> dict:
        if not USERNAME.fullmatch(username):
            return {"detail": "not a valid Instagram username"}
        try:
            return {"user": self._get(f"/users/username/{username}")}
        except HerascrapeNotFoundError as e:
            return {"detail": str(e)}

    def user_by_id_v2(self, pk) -> dict:
        # Returned, not raised: the contact scans skip that account and carry on.
        try:
            return {"user": self._get(f"/users/{pk}")}
        except (HerascrapeNotFoundError, HerascrapeUnavailableError, PrivateProfileError) as e:
            return {"error": str(e)}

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

    def user_highlights_v2(self, user_id, page_id: Optional[str] = None) -> dict:
        return self._get_user_list(f"/users/{user_id}/highlights", key="tray", cursor=page_id)

    def user_suggested_profiles_v2(self, user_id) -> dict:
        return {"users": self._get(f"/users/{user_id}/similar")["items"]}

    # ---- lists ----

    def user_medias_g2(self, user_id, next_page_id: Optional[str] = None) -> dict:
        return self._get_user_list(f"/users/{user_id}/posts", key="items", cursor=next_page_id, flat="true")

    def user_tag_medias_v2(self, user_id, page_id: Optional[str] = None) -> dict:
        return self._get_user_list(f"/users/{user_id}/tagged", key="items", cursor=page_id)

    def user_followers_g2(self, user_id, page_id: Optional[str] = None) -> dict:
        return self._get_user_list(f"/users/{user_id}/followers", key="users", cursor=page_id)

    def user_following_g2(self, user_id, page_id: Optional[str] = None) -> dict:
        return self._get_user_list(f"/users/{user_id}/following", key="users", cursor=page_id)

    def media_comments_v2(self, media_id, page_id: Optional[str] = None) -> dict:
        try:
            page = self._get(f"/posts/{media_id}/comments", min_id=page_id)
        except (HerascrapeNotFoundError, PrivateProfileError) as e:
            return {"detail": str(e)}  # one closed post must not end a scan of many
        except OsintServiceError as e:
            if not page_id:
                raise
            return {"error": str(e)}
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
