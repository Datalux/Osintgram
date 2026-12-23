"""Tests for the herascrape backend: OsintgramService -> HerascrapeClient -> recorded HTTP responses.

tests/fixtures/herascrape holds real API responses, trimmed to the fields the service reads, with
every name, id, text, date and URL replaced. No key, quota or network is needed.
"""
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import src.osint_service as svcmod
import src.web.app as appmod
from src.herascrape_backend import HerascrapeClient
from src.osint_service import (
    HikerAPIError,
    OsintgramService,
    OsintServiceError,
    PrivateProfileError,
    TargetNotFoundError,
    build_service,
)

FIXTURES = Path(__file__).parent / "fixtures" / "herascrape"


def recorded(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


UID = recorded("profile")["data"]["pk"]
UNAVAILABLE = {"status": "server_error", "error_code": "upstream_unavailable", "detail": "please retry"}


def refusal(code):
    return {"status": "error", "error_code": code, "detail": "refused"}


class FakeApi:
    """Serves recorded responses by path (and cursor), and keeps every request it got."""

    def __init__(self):
        self.requests = []
        self.routes = {
            "/users/username/someone": (200, recorded("profile")),
            f"/users/{UID}/about": (200, recorded("about")),
            f"/users/{UID}/posts": (200, recorded("posts_1")),
            f"/users/{UID}/posts?posts-cursor-2": (200, recorded("posts_2")),
            f"/users/{UID}/followers": (200, recorded("followers")),
            f"/users/{UID}/following": (200, recorded("following")),
            f"/users/{UID}/tagged": (200, recorded("tagged")),
            f"/users/{UID}/stories": (200, recorded("stories")),
            f"/users/{UID}/highlights": (200, recorded("highlights")),
            f"/users/{UID}/similar": (200, recorded("similar")),
            "/search/places": (200, recorded("places")),
        }

    def __call__(self, request):
        self.requests.append(request)
        cursor = request.url.params.get("cursor") or request.url.params.get("min_id")
        key = f"{request.url.path}?{cursor}" if cursor else request.url.path
        status, body = self.routes.get(key, (404, recorded("error_profile_not_found")))
        if status is None:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(status, json=body)

    def paths(self):
        return [request.url.path for request in self.requests]


@pytest.fixture
def api():
    return FakeApi()


@pytest.fixture
def service(api, monkeypatch):
    monkeypatch.setattr(svcmod, "RETRY_BASE_DELAY_SECONDS", 0)
    return OsintgramService("someone", HerascrapeClient("hs_test", transport=httpx.MockTransport(api)))


def test_profile_and_about(service, api):
    info = service.get_user_info()
    assert info["id"] == UID and info["follower_count"] > 0
    assert info["public_email"] == "contact@example.com"
    assert info["bio_links"] and info["profile_pic_url_hd"]
    assert service.get_user_propic()["url"] == info["profile_pic_url_hd"]
    about = service.get_account_about()
    assert (about["country"], about["date_joined"], about["former_usernames_count"]) == (
        "United States", "August 2013", 0)
    assert service.backend_name == "herascrape"
    assert all(r.headers["x-api-key"] == "hs_test" for r in api.requests)


def test_feed_commands_read_every_page(service, api):
    posts = recorded("posts_1")["data"]["items"] + recorded("posts_2")["data"]["items"]
    media = service.get_media_type()
    assert media["total"] == len(posts)
    assert media["photos"] and media["videos"] and media["carousels"] and media["video_plays_total"]
    assert all(p["thumbnail_url"] and p["media_url"] and p["permalink"] for p in media["previews"])
    assert [r.url.params.get("cursor") for r in api.requests[1:]] == [None, "posts-cursor-2"]
    assert service.get_posting_times()["posts"] == len(posts)
    assert service.get_total_likes()["like_counter"] == sum(p["like_count"] for p in posts)
    assert service.get_people_tagged_by_user()


def test_a_limit_stops_before_the_next_page(service, api):
    assert len(service.get_captions(limit_posts=2)) == 2
    assert len(service.get_followings(limit=2)) == 2
    assert not any("cursor" in r.url.params for r in api.requests)


def test_network_stories_and_highlights(service):
    assert [u["username"] for u in service.get_followers()] == [
        u["username"] for u in recorded("followers")["data"]["items"]]
    assert service.get_people_who_tagged()[0]["id"]
    tagged = service.get_tagged_posts()
    assert len(tagged) == len(recorded("tagged")["data"]["items"]) and tagged[0]["author"]["username"]
    assert service.audit_followers()
    assert {s["media_type"] for s in service.get_user_stories()} <= {"photo", "video"}
    assert len(service.get_user_stories()) == len(recorded("stories")["data"]["items"])
    highlight = service.get_highlights()[0]
    assert highlight["id"].isdigit() and highlight["thumbnail_url"] and highlight["last_updated"]
    assert len(service.get_suggested_profiles()) == len(recorded("similar")["data"]["items"])


def test_highlights_beyond_the_first_page_are_listed_and_counted(service, api):
    first, second = recorded("highlights"), recorded("highlights")
    first["data"].update(next_cursor="c2", has_more=True)
    api.routes[f"/users/{UID}/highlights"] = (200, first)
    api.routes[f"/users/{UID}/highlights?c2"] = (200, second)
    before = service.api_call_count
    assert len(service.get_highlights()) == len(first["data"]["items"]) + len(second["data"]["items"])
    assert service.api_call_count - before == 2


def test_comments_are_paged_and_a_missing_post_has_none(service, api):
    api.routes["/posts/123_456/comments"] = (200, recorded("comments_1"))
    api.routes["/posts/123_456/comments?comments-cursor-2"] = (200, recorded("comments_2"))
    comments = service.get_post_comments("123_456")
    assert len(comments) == 4
    assert all(c["username"] and c["user_id"] and c["comment"] for c in comments)
    assert service.get_post_comments("999") == []
    first_post = recorded("posts_1")["data"]["items"][0]["id"]
    api.routes[f"/posts/{first_post}/comments"] = (200, recorded("comments_2"))
    assert all(c["created_at"] for c in service.get_comment_data(limit_posts=1))


def test_a_restricted_post_does_not_end_a_comment_scan(service, api):
    first, second = (p["id"] for p in recorded("posts_1")["data"]["items"][:2])
    api.routes[f"/posts/{first}/comments"] = (403, refusal("geoblock_required"))
    api.routes[f"/posts/{second}/comments"] = (200, recorded("comments_2"))
    assert {c["post_id"] for c in service.get_comment_data(limit_posts=2)} == {second}


def test_place_search_uses_the_place_id_as_the_location(service, api):
    place = recorded("places")["data"]["items"][0]
    api.routes[f"/locations/{place['external_id']}/recent"] = (200, recorded("location_recent"))
    result = service.search_location("Colosseo Roma")
    assert result["place"]["name"] == place["name"] and result["place"]["lat"] == place["lat"]
    assert result["posts"] == 3 and result["authors"] and result["previews"][0]["author"]


def test_hashtag_search_reads_every_page_and_stops_at_an_empty_one(service, api):
    empty = {"status": "success", "data": {"items": [], "next_cursor": "hashtag-cursor-4", "has_more": True}}
    api.routes["/hashtags/milano/top"] = (200, recorded("hashtag_1"))
    api.routes["/hashtags/milano/top?hashtag-cursor-2"] = (200, recorded("hashtag_2"))
    api.routes["/hashtags/milano/top?hashtag-cursor-3"] = (200, empty)
    result = service.search_hashtag("#milano", limit=50)
    assert result["posts"] == 5 and len(result["authors"]) == 5
    assert all(p["author"] and p["thumbnail_url"] and p["permalink"] for p in result["previews"])
    assert api.paths().count("/hashtags/milano/top") == 3


def test_the_removed_hashtag_sort_says_so_without_a_request(service, api):
    before = len(api.requests)
    with pytest.raises(OsintServiceError, match="recent"):
        service.search_hashtag("milano", sort="recent")
    assert len(api.requests) == before


def test_unknown_target(api):
    with pytest.raises(TargetNotFoundError):
        OsintgramService("nobody", HerascrapeClient("hs_test", transport=httpx.MockTransport(api)))


def test_a_username_works_with_or_without_the_at_sign(service, api):
    transport = httpx.MockTransport(api)
    typed = OsintgramService("@someone", HerascrapeClient("hs_test", transport=transport))
    assert typed.get_user_info()["id"] == UID and typed.get_user_info()["username"] == "someone"
    assert service.compare_with("@someone", scope="followings")["other"]
    before = len(api.requests)
    for name in ("some one", "someone/", "a?b"):
        with pytest.raises(TargetNotFoundError):
            OsintgramService(name, HerascrapeClient("hs_test", transport=transport))
    assert len(api.requests) == before


def test_a_rejected_key_is_reported(api):
    api.routes["/users/username/someone"] = (401, recorded("error_unauthorized"))
    with pytest.raises(HikerAPIError, match="Invalid API key"):
        OsintgramService("someone", HerascrapeClient("hs_bad", transport=httpx.MockTransport(api)))


def test_a_private_account_is_an_error_not_an_empty_list(service, api):
    api.routes[f"/users/{UID}/followers"] = (403, recorded("error_private_account"))
    with pytest.raises(PrivateProfileError):
        service.get_followers()


def test_a_hidden_list_is_an_error_not_an_empty_list(service, api):
    hidden = {"status": "success", "data": {"items": [], "next_cursor": None, "has_more": False, "list_hidden": True}}
    api.routes[f"/users/{UID}/followers"] = (200, hidden)
    with pytest.raises(OsintServiceError, match="hides"):
        service.audit_followers()


@pytest.mark.parametrize("failure", [(503, UNAVAILABLE), (402, refusal("insufficient_balance")), (None, None)])
def test_an_error_mid_list_keeps_the_pages_already_fetched(service, api, failure):
    first = recorded("followers")
    first["data"].update(next_cursor="c2", has_more=True)
    api.routes[f"/users/{UID}/followers"] = (200, first)
    api.routes[f"/users/{UID}/followers?c2"] = failure
    assert len(service.get_followers()) == len(first["data"]["items"])
    assert "herascrape" in service.partial_warning


def test_an_outage_is_retried_then_reported(service, api):
    api.routes[f"/users/{UID}/followers"] = (503, UNAVAILABLE)
    before = service.api_call_count
    with pytest.raises(OsintServiceError, match="503"):
        service.get_followers()
    assert service.api_call_count - before == svcmod.RETRY_ATTEMPTS


def test_a_contact_scan_skips_accounts_that_fail(service, api):
    followers = [u["pk"] for u in recorded("followers")["data"]["items"]]
    failures = [(503, UNAVAILABLE), (403, recorded("error_private_account")), (None, None)]
    for pk, failure in zip(followers, failures):
        api.routes[f"/users/{pk}"] = failure
    api.routes[f"/users/{followers[3]}"] = (200, recorded("user_by_id"))
    assert [(m["id"], m["email"]) for m in service.get_followers_email()] == [
        (followers[3], "contact@example.com")]


def test_a_contact_scan_does_not_hide_a_suspended_key(service, api):
    for user in recorded("followers")["data"]["items"]:
        api.routes[f"/users/{user['pk']}"] = (403, refusal("account_suspended"))
    with pytest.raises(OsintServiceError, match="account_suspended"):
        service.get_followers_email()


def test_cached_responses_are_not_shared_between_backends(service, api):
    """A cursor cached from one backend would be rejected by the other."""
    class Client:  # HikerAPI's client class name
        def user_medias_g2(self, user_id):
            return {"response": {"items": []}, "next_page_id": "hiker-cursor"}

    other, cache = svcmod._CountingApiProxy(Client()), {}
    for proxy in (other, service.api):
        proxy.cache_store, proxy.cache_ttl_seconds = cache, 300
    other.user_medias_g2(UID)
    assert service.get_captions()


def test_it_is_only_ever_picked_explicitly(monkeypatch):
    monkeypatch.setenv("HERASCRAPE_API_KEY", "hs_test")
    monkeypatch.delenv("INSTAGRAM_BACKEND", raising=False)
    monkeypatch.setattr(svcmod, "resolve_hiker_token", lambda: None)
    monkeypatch.setattr("src.instagrapi_backend.session_exists", lambda: False)
    with pytest.raises(OsintServiceError, match="No backend configured"):
        build_service(None)
    monkeypatch.setenv("INSTAGRAM_BACKEND", "herascrape")
    assert build_service(None).backend_name == "herascrape"
    monkeypatch.delenv("HERASCRAPE_API_KEY")
    with pytest.raises(OsintServiceError, match="HERASCRAPE_API_KEY"):
        build_service(None)


def test_the_ui_offers_only_what_this_backend_covers(monkeypatch):
    client = TestClient(appmod.app, base_url="http://127.0.0.1:8000")

    def sort_choices():
        spec = next(s for s in client.get("/api/tools").json() if s["name"] == "search_hashtag")
        return next(p for p in spec["params"] if p["name"] == "sort")["choices"]

    monkeypatch.delenv("INSTAGRAM_BACKEND", raising=False)
    assert sort_choices() == ["top", "recent"] and "required" not in client.get("/api/token").json()
    monkeypatch.setenv("INSTAGRAM_BACKEND", "herascrape")
    assert sort_choices() == ["top"]
    assert client.get("/api/token").json()["required"] is False
    assert client.get("/api/balance").json() == {"available": False}
