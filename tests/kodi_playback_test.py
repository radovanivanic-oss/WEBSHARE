from __future__ import absolute_import

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit
from urllib.error import HTTPError, URLError
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
ADDON_ROOT = ROOT / "plugin.video.websharecrawler"
PROFILE_ROOT = Path(tempfile.mkdtemp(prefix="webshare-kodi-test-"))
if str(ADDON_ROOT) not in sys.path:
    sys.path.insert(0, str(ADDON_ROOT))


def install_kodi_stubs():
    xbmcvfs = types.ModuleType("xbmcvfs")
    xbmcvfs.translatePath = lambda value: str(PROFILE_ROOT)
    xbmcvfs.exists = lambda value: True
    xbmcvfs.mkdirs = lambda value: True
    sys.modules["xbmcvfs"] = xbmcvfs

    xbmc = types.ModuleType("xbmc")
    xbmc.LOGERROR = 4
    xbmc.LOGINFO = 1
    xbmc.NOTIFICATION_ERROR = 2
    xbmc.log = lambda *args, **kwargs: None
    xbmc.Player = type("Player", (), {})
    xbmc.Monitor = type("Monitor", (), {})
    sys.modules["xbmc"] = xbmc

    class Addon:
        def getSetting(self, key):
            return {"username": "fixture-user", "password": "fixture-password"}.get(key, "")

        def getAddonInfo(self, key):
            return "Fixture Addon"

        def openSettings(self):
            return None

    xbmcaddon = types.ModuleType("xbmcaddon")
    xbmcaddon.Addon = Addon
    sys.modules["xbmcaddon"] = xbmcaddon

    class ListItem:
        def __init__(self, label="", label2="", path=None):
            self.label = label
            self.label2 = label2
            self.path = path
            self.properties = {}

        def setProperty(self, key, value):
            self.properties[key] = value

        def setContentLookup(self, value):
            self.content_lookup = value

        def addContextMenuItems(self, items):
            self.context = items

        def setInfo(self, kind, info):
            self.info = (kind, info)

        def setArt(self, art):
            self.art = art

    class Dialog:
        def notification(self, *args, **kwargs):
            return None

    xbmcgui = types.ModuleType("xbmcgui")
    xbmcgui.ListItem = ListItem
    xbmcgui.Dialog = Dialog
    xbmcgui.NOTIFICATION_INFO = 1
    xbmcgui.NOTIFICATION_ERROR = 2
    xbmcgui.INPUT_ALPHANUM = 0
    sys.modules["xbmcgui"] = xbmcgui

    xbmcplugin = types.ModuleType("xbmcplugin")
    xbmcplugin.resolved = []
    xbmcplugin.added = []
    xbmcplugin.ended = []
    xbmcplugin.setResolvedUrl = lambda handle, succeeded, item: xbmcplugin.resolved.append(
        (handle, succeeded, item)
    )
    xbmcplugin.endOfDirectory = lambda *args, **kwargs: xbmcplugin.ended.append((args, kwargs))
    xbmcplugin.addDirectoryItem = lambda *args, **kwargs: xbmcplugin.added.append((args, kwargs))
    xbmcplugin.setContent = lambda *args, **kwargs: None
    sys.modules["xbmcplugin"] = xbmcplugin


install_kodi_stubs()

import resources.lib.webshare as webshare
import resources.lib.catalog_api as catalog_api
import resources.lib.metadata as metadata
import resources.lib.store as catalog_store


def load_addon_module():
    sys.argv = ["plugin://plugin.video.websharecrawler", "1", ""]
    spec = importlib.util.spec_from_file_location("webshare_kodi_default_test", ADDON_ROOT / "default.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


addon = load_addon_module()


class FakeResponse:
    def __init__(self, body):
        self.body = body.encode("utf-8") if isinstance(body, str) else body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return self.body


class QueueTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout=30):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return FakeResponse(response)


def xml(body):
    return "<response>{}</response>".format(body)


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.profile = PROFILE_ROOT / self._testMethodName
        self.profile.mkdir(parents=True, exist_ok=True)
        self.cache_patch = mock.patch.object(webshare, "_cache_dir", return_value=str(self.profile))
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)

    def resolver(self):
        return webshare.WebshareResolver("fixture-user", "fixture-password")

    def test_valid_login_response_hashes_password(self):
        transport = QueueTransport(xml("<status>OK</status><salt>fixture-salt</salt>"), xml("<status>OK</status><token>fixture-wst</token>"))
        with mock.patch.object(webshare, "urlopen", transport):
            token = self.resolver()._login()
        self.assertEqual(token, "fixture-wst")
        self.assertEqual(len(transport.requests), 2)
        salt_payload = parse_qs(transport.requests[0].data.decode("utf-8"))
        login_payload = parse_qs(transport.requests[1].data.decode("utf-8"))
        self.assertEqual(salt_payload["username_or_email"], ["fixture-user"])
        self.assertNotEqual(login_payload["password"], ["fixture-password"])
        self.assertNotIn("fixture-password", transport.requests[1].data.decode("utf-8"))

    def test_invalid_login_is_sanitized(self):
        transport = QueueTransport(xml("<status>OK</status><salt>fixture-salt</salt>"), xml("<status>FAIL</status><code>AUTH_FAILED</code><message>wst=fixture-wst password=fixture-password</message>"))
        with mock.patch.object(webshare, "urlopen", transport):
            with self.assertRaises(webshare.ResolverError) as raised:
                self.resolver()._login()
        self.assertIn("authentication", str(raised.exception).lower())
        self.assertNotIn("fixture-wst", str(raised.exception))
        self.assertNotIn("fixture-password", str(raised.exception))

    def test_valid_cached_wst_is_used(self):
        (self.profile / "wst.json").write_text(json.dumps({"wst": "cached-wst", "expires_at": 4_000_000_000}), encoding="utf-8")
        resolver = self.resolver()
        resolver._login = mock.Mock(side_effect=AssertionError("login should not run"))
        self.assertEqual(resolver._get_wst(), "cached-wst")

    def test_expired_wst_is_replaced(self):
        (self.profile / "wst.json").write_text(json.dumps({"wst": "expired-wst", "expires_at": 1}), encoding="utf-8")
        resolver = self.resolver()
        resolver._login = mock.Mock(return_value="fresh-wst")
        self.assertEqual(resolver._get_wst(), "fresh-wst")
        self.assertEqual(json.loads((self.profile / "wst.json").read_text(encoding="utf-8"))["wst"], "fresh-wst")

    def test_successful_file_link_propagates_ident_and_requests_https(self):
        transport = QueueTransport(xml("<status>OK</status><link>https://media.example.test/video.mkv?signature=fixture</link>"))
        with mock.patch.object(webshare, "urlopen", transport):
            link = self.resolver()._file_link("fixture-ident", "fixture-wst")
        self.assertTrue(link.startswith("https://"))
        payload = parse_qs(transport.requests[0].data.decode("utf-8"))
        self.assertEqual(payload["ident"], ["fixture-ident"])
        self.assertEqual(payload["wst"], ["fixture-wst"])
        self.assertEqual(payload["force_https"], ["1"])
        self.assertEqual(payload["download_type"], ["video_stream"])

    def test_missing_link_fails(self):
        transport = QueueTransport(xml("<status>OK</status>"))
        with mock.patch.object(webshare, "urlopen", transport):
            with self.assertRaisesRegex(webshare.ResolverError, "stream link"):
                self.resolver()._file_link("fixture-ident", "fixture-wst")

    def test_malformed_xml_fails(self):
        with mock.patch.object(webshare, "urlopen", QueueTransport("<response>")):
            with self.assertRaises(webshare.ResolverError):
                self.resolver()._file_link("fixture-ident", "fixture-wst")

    def test_network_failure_is_normalized(self):
        with mock.patch.object(webshare, "urlopen", QueueTransport(URLError("fixture-network"))):
            with self.assertRaisesRegex(webshare.ResolverError, "network request failed"):
                self.resolver()._file_link("fixture-ident", "fixture-wst")

    def test_unavailable_file_is_normalized(self):
        response = xml("<status>FAIL</status><code>FILE_NOT_FOUND</code><message>fixture unavailable</message>")
        with mock.patch.object(webshare, "urlopen", QueueTransport(response)):
            with self.assertRaisesRegex(webshare.ResolverError, "file unavailable"):
                self.resolver()._file_link("fixture-ident", "fixture-wst")
    def test_http_403_does_not_claim_file_is_unavailable(self):
        response = HTTPError("https://webshare.cz/api/file_link/", 403, "forbidden", {}, None)
        with mock.patch.object(webshare, "urlopen", QueueTransport(response)):
            with self.assertRaisesRegex(webshare.ResolverError, "availability was not determined") as raised:
                self.resolver()._file_link("fixture-ident", "fixture-wst")
        self.assertNotIn("file unavailable", str(raised.exception).lower())

    def test_http_429_is_classified_as_temporary(self):
        response = HTTPError("https://webshare.cz/api/file_link/", 429, "rate limited", {}, None)
        with mock.patch.object(webshare, "urlopen", QueueTransport(response)):
            with self.assertRaisesRegex(webshare.ResolverError, "rate limit"):
                self.resolver()._file_link("fixture-ident", "fixture-wst")

    def test_https_link_is_accepted(self):
        self.assertEqual(webshare._validate_stream_url("https://media.example.test/path"), "https://media.example.test/path")

    def test_non_https_or_hostless_link_is_rejected(self):
        for link in ("http://media.example.test/path", "file:///tmp/video.mkv", "https://"):
            with self.subTest(link=link):
                with self.assertRaisesRegex(webshare.ResolverError, "unsafe stream link"):
                    webshare._validate_stream_url(link)

    def test_cached_unsafe_link_is_not_returned(self):
        (self.profile / "resolved_urls.json").write_text(json.dumps({"fixture-ident": {"url": "http://media.example.test/video", "expires_at": 4_000_000_000}}), encoding="utf-8")
        resolver = self.resolver()
        resolver._file_link = mock.Mock(return_value="https://media.example.test/fresh")
        resolver._get_wst = mock.Mock(return_value="fixture-wst")
        self.assertEqual(resolver.resolve("fixture-ident"), "https://media.example.test/fresh")

    def test_auth_failure_refreshes_invalid_wst(self):
        auth_failure = xml("<status>FAIL</status><code>AUTH_FAILED</code><message>fixture token rejected</message>")
        success = xml("<status>OK</status><link>https://media.example.test/refreshed</link>")
        resolver = self.resolver()
        resolver._get_wst = mock.Mock(side_effect=["cached-wst", "fresh-wst"])
        transport = QueueTransport(auth_failure, success)
        with mock.patch.object(webshare, "urlopen", transport):
            self.assertEqual(resolver.resolve("fixture-ident"), "https://media.example.test/refreshed")
        self.assertEqual(parse_qs(transport.requests[0].data.decode("utf-8"))["wst"], ["cached-wst"])
        self.assertEqual(parse_qs(transport.requests[1].data.decode("utf-8"))["wst"], ["fresh-wst"])

    def test_api_error_does_not_leak_wst_or_password(self):
        response = xml("<status>FAIL</status><code>AUTH_FAILED</code><message>wst=fixture-wst password=fixture-password</message>")
        with mock.patch.object(webshare, "urlopen", QueueTransport(response)):
            with self.assertRaises(webshare.ResolverError) as raised:
                self.resolver()._file_link("fixture-ident", "fixture-wst")
        self.assertNotIn("fixture-wst", str(raised.exception))
        self.assertNotIn("fixture-password", str(raised.exception))

    def test_token_masking_is_redacted(self):
        masked = webshare._mask_token("fixture-wst-value")
        self.assertEqual(masked, "fixt...alue")
        self.assertNotEqual(masked, "fixture-wst-value")

    def test_search_parses_episode_fields_without_credentials(self):
        response = xml(
            "<status>OK</status><total>1</total>"
            "<file><ident>episode-ident</ident>"
            "<name>Gold.Rush.S17E02.1080p.HEVC.x265-MeGusta.mkv</name>"
            "<type>mkv</type><size>1234</size><password>0</password>"
            "<positive_votes>7</positive_votes><negative_votes>1</negative_votes></file>"
        )
        transport = QueueTransport(response)
        with mock.patch.object(webshare, "urlopen", transport):
            result = webshare.WebshareResolver("", "").search_series("Gold Rush")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["files"][0]["ident"], "episode-ident")
        self.assertEqual(result["files"][0]["season_number"], 17)
        self.assertEqual(result["files"][0]["episode_number"], 2)
        self.assertEqual(result["files"][0]["series_title"], "Gold Rush")
        payload = parse_qs(transport.requests[0].data.decode("utf-8"))
        self.assertNotIn("wst", payload)
        self.assertEqual(payload["category"], ["video"])

    def test_search_all_reads_multiple_pages_and_deduplicates_idents(self):
        first = xml(
            "<status>OK</status><total>2</total>"
            "<file><ident>one</ident><name>Show.S01E01.mkv</name><size>1</size></file>"
        )
        second = xml(
            "<status>OK</status><total>2</total>"
            "<file><ident>one</ident><name>Show.S01E01.mkv</name><size>1</size></file>"
            "<file><ident>two</ident><name>Show.S01E02.mkv</name><size>2</size></file>"
        )
        transport = QueueTransport(first, second)
        with mock.patch.object(webshare, "urlopen", transport):
            result = webshare.WebshareResolver("", "").search_all("Show", max_files=2, page_size=1)
        self.assertEqual([row["ident"] for row in result["files"]], ["one", "two"])
        self.assertEqual(len(transport.requests), 2)


class KodiPlaybackTests(unittest.TestCase):
    def setUp(self):
        addon.xbmcplugin.resolved[:] = []
        addon.xbmcplugin.ended[:] = []
        self.store = mock.Mock()
        self.store.get_item.return_value = {"title": "Fixture title"}
        self.settings = {"username": "fixture-user", "password": "fixture-password"}
        self.setting_patch = mock.patch.object(addon, "setting", side_effect=lambda key, default="": self.settings.get(key, default))
        self.store_patch = mock.patch.object(addon, "store", return_value=self.store)
        self.notify_patch = mock.patch.object(addon, "notify")
        self.setting_patch.start()
        self.store_patch.start()
        self.notify_patch.start()
        self.addCleanup(self.setting_patch.stop)
        self.addCleanup(self.store_patch.stop)
        self.addCleanup(self.notify_patch.stop)

    def test_successful_resolution_calls_kodi_set_resolved_url(self):
        resolver = mock.Mock()
        resolver.resolve.return_value = "https://media.example.test/fixture.mkv"
        with mock.patch.object(addon, "WebshareResolver", return_value=resolver):
            addon.play_video({"ident": "fixture-ident", "title": "Fixture title"})
        self.assertEqual(resolver.resolve.call_args.args, ("fixture-ident",))
        self.assertEqual(len(addon.xbmcplugin.resolved), 1)
        handle, succeeded, item = addon.xbmcplugin.resolved[0]
        self.assertEqual(handle, 1)
        self.assertTrue(succeeded)
        self.assertEqual(item.path, "https://media.example.test/fixture.mkv")
        self.assertEqual(item.properties["IsPlayable"], "true")
        self.assertEqual(addon.xbmcplugin.ended[-1][1], {"succeeded": True})
        self.store.record_play_start.assert_called_once_with("fixture-ident")

    def test_failed_resolution_sets_resolved_url_false(self):
        resolver = mock.Mock()
        resolver.resolve.side_effect = addon.ResolverError("Webshare file unavailable.")
        with mock.patch.object(addon, "WebshareResolver", return_value=resolver):
            addon.play_video({"ident": "fixture-ident", "title": "Fixture title"})
        self.assertEqual(len(addon.xbmcplugin.resolved), 1)
        self.assertFalse(addon.xbmcplugin.resolved[0][1])
        self.assertEqual(addon.xbmcplugin.ended[-1][1], {"succeeded": False})
        self.store.record_play_start.assert_not_called()


class KodiSearchTests(unittest.TestCase):
    def setUp(self):
        self.store = mock.Mock()
        self.store_patch = mock.patch.object(addon, "store", return_value=self.store)
        self.notify_patch = mock.patch.object(addon, "notify")
        self.store_patch.start()
        self.notify_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.addCleanup(self.notify_patch.stop)

    def dialog_input(self, value):
        return mock.patch.object(addon.xbmcgui.Dialog, "input", return_value=value, create=True)

    def capture_directory(self):
        added = []
        ended = []
        add_patch = mock.patch.object(
            addon.xbmcplugin,
            "addDirectoryItem",
            side_effect=lambda *args, **kwargs: added.append((args, kwargs)),
        )
        end_patch = mock.patch.object(
            addon.xbmcplugin,
            "endOfDirectory",
            side_effect=lambda *args, **kwargs: ended.append((args, kwargs)),
        )
        return added, ended, add_patch, end_patch

    @staticmethod
    def route_params(item_call):
        args, _kwargs = item_call
        return dict(parse_qsl(urlsplit(args[1]).query))

    def test_search_entries_are_directories(self):
        added, _ended, add_patch, end_patch = self.capture_directory()
        with add_patch, end_patch:
            addon.search_menu()
            with mock.patch.object(addon, "catalog_api", return_value=mock.Mock(categories=mock.Mock(return_value=[]))):
                addon.api_root_menu()
            addon.api_movies_menu()
            addon.api_series_menu()

        search_items = [
            (call, self.route_params(call))
            for call in added
            if self.route_params(call).get("action") in ("search", "api_search", "api_search_menu")
        ]
        self.assertGreaterEqual(len(search_items), 8)
        self.assertTrue(all(call[1].get("isFolder") is True for call, _params in search_items))

    def test_api_search_menu_exposes_only_populated_catalog_categories(self):
        client = mock.Mock()
        client.categories.return_value = [
            {"id": "movies", "title": "Filmy", "count": 300849},
            {"id": "series", "title": "Seriály", "count": 62989},
            {"id": "concerts", "title": "Koncerty", "count": 1767},
            {"id": "anime", "title": "Anime", "count": 0},
        ]
        added, ended, add_patch, end_patch = self.capture_directory()
        with add_patch, end_patch, mock.patch.object(addon, "catalog_api", return_value=client):
            addon.api_search_menu()
        labels = [call[0][2].label for call in added]
        self.assertEqual(labels, ["Všetko", "Filmy", "Seriály", "Hľadať Koncerty"])
        routes = [self.route_params(call) for call in added]
        self.assertEqual(routes[3]["category"], "concerts")
        self.assertTrue(all(call[1].get("isFolder") is True for call in added))
        self.assertEqual(ended[-1][1], {"succeeded": True})

    def test_api_media_sets_category_specific_content_type(self):
        client = mock.Mock()
        client.media.return_value = {"data": [], "pagination": {"pages": 1, "has_more": False}}
        content = []
        with mock.patch.object(addon, "catalog_api", return_value=client), mock.patch.object(
            addon.xbmcplugin, "setContent", side_effect=lambda *args: content.append(args[1])
        ):
            for category, expected in (("movies", "movies"), ("series", "tvshows"), ("concerts", "videos")):
                with self.subTest(category=category):
                    addon.api_media({"category": category})
        self.assertEqual(content, ["movies", "tvshows", "videos"])

    def test_public_catalog_genre_and_language_filter_routes_render_results(self):
        client = mock.Mock()
        client.filters.side_effect = lambda name, category: {
            "genres": [{"value": "Science Fiction", "count": 1}],
            "languages": [{"value": "CZ", "count": 1}],
        }[name]
        added, ended, add_patch, end_patch = self.capture_directory()
        with add_patch, end_patch, mock.patch.object(addon, "catalog_api", return_value=client):
            addon.api_genres_menu({"category": "movies"})
            addon.api_languages_menu({"category": "movies"})

        routes = [self.route_params(call) for call in added]
        self.assertEqual(routes[0]["action"], "api_media")
        self.assertEqual(routes[0]["genre"], "Science Fiction")
        self.assertEqual(routes[1]["action"], "api_media")
        self.assertEqual(routes[1]["language"], "CZ")
        self.assertEqual(ended[-1][1], {"succeeded": True})

    def test_api_media_uses_correct_kodi_mediatype_for_episode_and_video(self):
        captured = []
        with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append(args[2])):
            addon.add_api_media({"id": 1, "title": "Fixture episode", "media_type": "episode", "year": 2024})
            addon.add_api_media({"id": 2, "title": "Fixture concert", "media_type": "video", "year": 2024})
        self.assertEqual(captured[0].info[1]["mediatype"], "episode")
        self.assertEqual(captured[1].info[1]["mediatype"], "video")

    def test_api_media_prefers_central_display_title_and_preserves_original_title(self):
        captured = []
        with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append(args[2])):
            addon.add_api_media({
                "id": 1,
                "title": "결혼의 완성",
                "display_title": "Marriage's Completion",
                "original_title": "결혼의 완성",
                "media_type": "tv",
                "year": 2026,
            })
        self.assertEqual(captured[0].label, "Marriage's Completion (2026)")
        self.assertEqual(captured[0].info[1]["title"], "Marriage's Completion")
        self.assertEqual(captured[0].info[1]["originaltitle"], "결혼의 완성")

    def test_static_catalog_is_the_default_catalog_path(self):
        with mock.patch.object(addon.ADDON, "getSetting", return_value=""):
            self.assertTrue(addon.use_static_catalog())
            self.assertEqual(addon.catalog_mode(), "static")

    def test_catalog_mode_precedence_is_explicit(self):
        def settings(key):
            return {"use_static_catalog": "true", "use_catalog_api": "true"}.get(key, "")
        with mock.patch.object(addon.ADDON, "getSetting", side_effect=settings):
            self.assertEqual(addon.catalog_mode(), "static")
        def api_settings(key):
            return {"use_static_catalog": "false", "use_catalog_api": "true", "catalog_api_url": "https://catalog.example/api"}.get(key, "")
        with mock.patch.object(addon.ADDON, "getSetting", side_effect=api_settings):
            self.assertEqual(addon.catalog_mode(), "api")

    def test_media_labels_are_library_style_and_hide_variant_counts(self):
        captured = []
        with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append(args[2])):
            addon.add_api_media({"id": 1, "title": "Movie", "media_type": "movie", "year": 2026, "available_files_count": 7})
            addon.add_api_media({"id": 2, "title": "Episode", "media_type": "episode", "year": 2026, "season_number": 2, "episode_number": 3})
        self.assertEqual(captured[0].label, "Movie (2026)")
        self.assertNotIn("verzi", captured[0].label.lower())
        self.assertEqual(captured[1].label, "Episode (S02E03)")

    def test_technical_variant_label_and_size_are_deterministic(self):
        row = {
            "name": "Enola Holmes 3 2160p HDR.mkv",
            "size": 14 * 1024 ** 3 + 512 * 1024 ** 2,
            "resolution": "2160p",
            "video_codec": "hevc",
            "audio_codec": "eac3",
            "hdr": True,
            "dolby_vision": False,
            "languages": ["CZ", "SK"],
            "has_dubbing": True,
            "has_subtitles": True,
            "source": "WEB-DL",
        }
        self.assertEqual(addon.human_file_size(734 * 1024 ** 2), "734 MB")
        self.assertEqual(addon.human_file_size(14 * 1024 ** 3 + 512 * 1024 ** 2), "14.5 GB")
        label = addon.api_file_label(row)
        self.assertIn("2160p", label)
        self.assertIn("HEVC", label)
        self.assertIn("HDR", label)
        self.assertIn("CZ/SK", label)
        self.assertIn("14.5 GB", label)
        self.assertNotIn("Dolby Vision", label)

    def test_sparse_variant_falls_back_to_filename_and_size(self):
        label = addon.api_file_label({"name": "Archive release.mkv", "size": 734 * 1024 ** 2})
        self.assertEqual(label, "Archive release.mkv • 734 MB")

    def test_variant_sort_prefers_quality_then_stable_id(self):
        rows = [
            {"id": 3, "ident": "low", "name": "low.mkv", "size": 1, "resolution": "720p"},
            {"id": 2, "ident": "hdr", "name": "hdr.mkv", "size": 1, "resolution": "1080p", "hdr": True},
            {"id": 1, "ident": "plain", "name": "plain.mkv", "size": 2, "resolution": "1080p"},
        ]
        ordered = sorted(rows, key=addon.variant_sort_key)
        self.assertEqual([row["ident"] for row in ordered], ["hdr", "plain", "low"])

    def test_variant_rows_retain_parent_media_metadata(self):
        client = mock.Mock()
        client.detail.return_value = {
            "id": 4576, "title": "Enola Holmes 3", "display_title": "Enola Holmes 3",
            "media_type": "movie", "year": 2026, "overview": "Český popis.",
            "poster_url": "https://img/poster.jpg", "backdrop_url": "https://img/backdrop.jpg",
        }
        client.files.return_value = {"data": [{"id": 1, "ident": "enola-1", "name": "Enola.mkv", "size": 734 * 1024 ** 2}], "pagination": {"pages": 1}}
        captured = []
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append(args[2])), \
             mock.patch.object(addon.xbmcplugin, "endOfDirectory"):
            addon.api_media_detail({"media_id": "4576"})
        self.assertEqual(captured[0].info[1]["plot"], "Český popis.")
        self.assertEqual(captured[0].art["poster"], "https://img/poster.jpg")
        self.assertEqual(captured[0].art["fanart"], "https://img/backdrop.jpg")
        self.assertEqual(captured[0].info[1]["title"], "Enola Holmes 3")

    def test_normal_settings_do_not_expose_private_or_legacy_catalog_urls(self):
        settings_xml = (ADDON_ROOT / "resources" / "settings.xml").read_text(encoding="utf-8")
        self.assertNotIn("192.168.2.226", settings_xml)
        for legacy_id in ("catalog_url", "fallback_catalog_url", "movie_catalog_url", "series_catalog_url", "documentary_catalog_url", "sport_catalog_url", "anime_catalog_url", "music_catalog_url", "other_catalog_url"):
            self.assertNotIn('id="{}"'.format(legacy_id), settings_xml)

    def test_real_router_keyboard_api_rendering_and_detail_route(self):
        client = mock.Mock()
        client.search.return_value = {
            "data": [
                {
                    "id": 272158,
                    "title": "Počiatok",
                    "original_title": "Inception",
                    "media_type": "movie",
                    "year": 2010,
                    "versions": 1,
                    "genres": [],
                }
            ],
            "pagination": {"pages": 1, "has_more": False},
        }
        added, ended, add_patch, end_patch = self.capture_directory()
        original_argv = sys.argv[:]
        try:
            with add_patch, end_patch, self.dialog_input("Inception 2010"):
                with mock.patch.object(addon, "catalog_api", return_value=client):
                    sys.argv = [addon.BASE_URL, str(addon.HANDLE), "?" + urlencode({"action": "api_search", "category": "movies"})]
                    addon.router()
        finally:
            sys.argv = original_argv

        self.assertEqual(client.search.call_args.args, ("Inception 2010",))
        self.assertEqual(len(added), 1)
        self.assertEqual(self.route_params(added[0]), {"action": "api_media_select", "media_id": "272158"})
        self.assertFalse(added[0][1].get("isFolder"))
        self.assertEqual(ended[-1][1], {"succeeded": True})

    def test_api_search_queries_and_unicode_are_forwarded(self):
        client = mock.Mock()
        client.search.return_value = {"data": [], "pagination": {"pages": 1, "has_more": False}}
        with mock.patch.object(addon, "catalog_api", return_value=client):
            for query in ("Inception", "Inception 2010", "Počiatok"):
                with self.subTest(query=query), self.dialog_input(query):
                    addon.api_search({"category": "movies"})
        self.assertEqual([call.args[0] for call in client.search.call_args_list], ["Inception", "Inception 2010", "Počiatok"])

    def test_api_search_cancel_and_empty_query_do_not_call_api(self):
        client = mock.Mock()
        with mock.patch.object(addon, "catalog_api", return_value=client):
            with self.dialog_input(""):
                addon.api_search({})
        client.search.assert_not_called()
        self.store.add_search.assert_not_called()

    def test_live_series_refresh_filters_spin_offs_and_caches_results(self):
        self.store.metadata_get_many.return_value = {}
        resolver = mock.Mock()
        resolver.search_series.return_value = {
            "total": 3,
            "files": [
                {"ident": "main", "series_title": "Gold Rush", "season_number": 17, "episode_number": 1},
                {"ident": "variant", "series_title": "Gold Rush", "season_number": 17, "episode_number": 1},
                {"ident": "spin-off", "series_title": "Gold Rush Mine Rescue", "season_number": 1, "episode_number": 1},
            ],
        }
        with mock.patch.object(addon, "WebshareResolver", return_value=resolver), mock.patch.object(
            addon, "bool_setting", side_effect=lambda key, default=False: default if key == "live_series_refresh" else default
        ):
            rows = addon.load_live_series_files("27122", {"title": "Gold Rush"})
        self.assertEqual([row["ident"] for row in rows], ["main", "variant"])
        self.store.metadata_set.assert_called_once()

    def test_live_episode_is_playable_and_uses_source_selector_route(self):
        added, _ended, add_patch, end_patch = self.capture_directory()
        detail = {
            "title": "Gold Rush",
            "display_title": "Gold Rush",
            "overview": "Fixture episode description",
            "year": 2026,
        }
        rows = [{"ident": "fixture-ident"}, {"ident": "fixture-variant"}]
        with add_patch, end_patch:
            addon.add_live_episode("27122", detail, 17, 1, rows)
        self.assertEqual(len(added), 1)
        self.assertEqual(
            self.route_params(added[0]),
            {"action": "live_media_select", "episode": "1", "media_id": "27122", "season": "17"},
        )
        self.assertFalse(added[0][1].get("isFolder"))
        self.assertEqual(added[0][0][2].properties["IsPlayable"], "true")
        self.assertFalse(added[0][0][2].content_lookup)
        self.assertEqual(added[0][0][2].info[1]["plot"], "Fixture episode description")

    def test_api_response_shape_renders_multiple_items_and_missing_pagination(self):
        client = mock.Mock()
        client.search.return_value = {
            "data": [
                {"id": 1, "title": "Inception", "media_type": "movie", "year": 2010, "versions": 1, "genres": []},
                {"id": 2, "title": "Počiatok", "media_type": "movie", "year": 2010, "versions": 1, "genres": []},
            ]
        }
        added, ended, add_patch, end_patch = self.capture_directory()
        with add_patch, end_patch, mock.patch.object(addon, "catalog_api", return_value=client):
            with self.dialog_input("Inception"):
                addon.api_search({})
        self.assertEqual(len(added), 2)
        self.assertEqual([self.route_params(call)["media_id"] for call in added], ["1", "2"])
        self.assertEqual(ended[-1][1], {"succeeded": True})

    def test_malformed_api_results_fail_as_directory_error(self):
        for response in (None, [], {"data": ["not-a-media-object"]}, {"data": "not-a-list"}):
            with self.subTest(response=response):
                client = mock.Mock()
                client.search.return_value = response
                added, ended, add_patch, end_patch = self.capture_directory()
                with add_patch, end_patch, mock.patch.object(addon, "catalog_api", return_value=client):
                    with self.dialog_input("Inception"):
                        addon.api_search({})
                self.assertEqual(added, [])
                self.assertEqual(ended[-1][1], {"succeeded": False})

    def test_search_menu_keyboard_query_propagates_to_movie_route(self):
        with self.dialog_input("Inception 2010"):
            with mock.patch.object(addon, "movie_groups") as movie_groups:
                addon.search({"media_type": "movie"})
        self.store.add_search.assert_called_once_with("Inception 2010")
        movie_groups.assert_called_once_with({"q": "Inception 2010", "media_type": "movie"})

    def test_cancel_and_empty_search_end_safely(self):
        with mock.patch.object(addon.xbmcplugin, "endOfDirectory") as end_directory:
            with self.dialog_input(""):
                addon.search({})
        end_directory.assert_called_once_with(addon.HANDLE)
        self.store.add_search.assert_not_called()

    def test_plugin_route_encodes_unicode_and_punctuation(self):
        route = addon.addon_url({"action": "search", "q": "Inception 2010 & Žena"})
        params = dict(parse_qsl(urlsplit(route).query))
        self.assertEqual(params, {"action": "search", "q": "Inception 2010 & Žena"})

    def test_api_search_propagates_query_and_constructs_results(self):
        client = mock.Mock()
        client.search.return_value = {
            "data": [{"id": 7, "title": "Inception", "media_type": "movie", "year": 2010, "versions": 1}],
            "pagination": {"pages": 1, "has_more": False},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client):
            with self.dialog_input("Inception 2010"):
                with mock.patch.object(addon, "add_api_media") as add_media:
                    addon.api_search({"category": "movies"})
        client.search.assert_called_once()
        self.assertEqual(client.search.call_args.args, ("Inception 2010",))
        self.assertEqual(add_media.call_args.args[0]["id"], 7)

    def test_api_error_and_malformed_response_are_safe(self):
        client = mock.Mock()
        client.search.side_effect = catalog_api.CatalogApiError("fixture API error")
        with mock.patch.object(addon, "catalog_api", return_value=client):
            with self.dialog_input("Inception"):
                with mock.patch.object(addon.xbmcplugin, "endOfDirectory") as end_directory:
                    addon.api_search({})
        self.assertEqual(end_directory.call_args.kwargs, {"succeeded": False})

        transport = QueueTransport("not-json")
        with mock.patch.object(catalog_api, "urlopen", transport):
            with self.assertRaises(catalog_api.CatalogApiError):
                catalog_api.CatalogApiClient("https://catalog.example/api").search("Inception 2010 & Žena")
        query = parse_qs(urlsplit(transport.requests[0].full_url).query)
        self.assertEqual(query["q"], ["Inception 2010 & Žena"])

        for status in (400, 500):
            transport = QueueTransport(HTTPError("https://catalog.example/api/search", status, "fixture", None, None))
            with mock.patch.object(catalog_api, "urlopen", transport):
                with self.assertRaises(catalog_api.CatalogApiError):
                    catalog_api.CatalogApiClient("https://catalog.example/api").search("Inception")

        transport = QueueTransport(URLError("fixture-network"))
        with mock.patch.object(catalog_api, "urlopen", transport):
            with self.assertRaises(catalog_api.CatalogApiError):
                catalog_api.CatalogApiClient("https://catalog.example/api").search("Inception")

    def test_api_file_ident_uses_existing_playback_route(self):
        captured = []
        with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append((args, kwargs))):
            addon.add_api_file(
                {"ident": "fixture-ident", "name": "Inception 2010.mkv", "size": 1000, "extension": "mkv", "resolution": "1080p"},
                {"title": "Inception", "media_type": "movie", "year": 2010},
                {"genres": []},
            )
        self.assertEqual(len(captured), 1)
        args, kwargs = captured[0]
        params = dict(parse_qsl(urlsplit(args[1]).query))
        self.assertEqual(params, {"action": "play", "ident": "fixture-ident", "title": "Inception"})
        self.assertFalse(kwargs.get("isFolder"))
        self.assertEqual(args[2].properties["IsPlayable"], "true")

    def test_static_movie_detail_renders_provider_genre_objects_and_all_variants(self):
        client = mock.Mock()
        client.detail.return_value = {
            "id": 4576,
            "title": "Enola Holmes 3",
            "display_title": "Enola Holmes 3",
            "media_type": "movie",
            "year": 2026,
            "overview": "Český popis Enoly Holmesovej 3.",
            "genres": [{"id": 9648, "name": "Mystery"}, {"id": 35, "name": "Comedy"}],
        }
        client.metadata.return_value = {
            "genres": [{"id": 9648, "name": "Mystery"}, {"id": 35, "name": "Comedy"}],
        }
        client.files.return_value = {
            "data": [
                {"ident": "enola-{}".format(index), "name": "Enola Holmes 3 {}.mkv".format(index), "size": 1000, "extension": "mkv", "resolution": "1080p"}
                for index in range(7)
            ],
            "pagination": {"pages": 1},
        }
        captured = []
        with mock.patch.object(addon, "catalog_api", return_value=client):
            with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append((args, kwargs))):
                with mock.patch.object(addon.xbmcplugin, "endOfDirectory"):
                    addon.api_media_detail({"media_id": "4576"})
        self.assertEqual(len(captured), 7)
        self.assertTrue(all(not kwargs.get("isFolder") for _, kwargs in captured))
        self.assertEqual(
            [dict(parse_qsl(urlsplit(args[1]).query))["ident"] for args, _ in captured],
            ["enola-{}".format(index) for index in range(7)],
        )
        self.assertEqual(captured[0][0][2].info[1]["genre"], "Mystery / Comedy")
        self.assertEqual(captured[0][0][2].info[1]["plot"], "Český popis Enoly Holmesovej 3.")

    def test_movie_selection_uses_native_details_aware_dialog_and_preserves_ident(self):
        client = mock.Mock()
        client.detail.return_value = {
            "id": 4576, "title": "Enola Holmes 3", "display_title": "Enola Holmes 3",
            "media_type": "movie", "year": 2026, "overview": "Popis", "poster_url": "poster", "backdrop_url": "backdrop",
        }
        client.files.return_value = {
            "data": [
                {"id": 1, "ident": "enola-low", "name": "low.mkv", "size": 1, "resolution": "720p"},
                {"id": 2, "ident": "enola-high", "name": "high.mkv", "size": 2, "resolution": "1080p", "video_codec": "HEVC"},
            ],
            "pagination": {"pages": 1},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcgui.Dialog, "select", return_value=0, create=True) as select, \
             mock.patch.object(addon, "play_video") as play:
            addon.api_media_select({"media_id": "4576"})
        self.assertEqual(select.call_args.args[0], "Enola Holmes 3")
        self.assertEqual(len(select.call_args.args[1]), 2)
        self.assertIn("1080p", select.call_args.args[1][0].label)
        self.assertIn("720p", select.call_args.args[1][1].label)
        self.assertEqual(select.call_args.kwargs, {"useDetails": True})
        self.assertEqual(play.call_args.args[0]["ident"], "enola-high")
        self.assertEqual(select.call_args.args[1][1].info[1]["plot"], "Popis")
        self.assertEqual(select.call_args.args[1][1].art["fanart"], "backdrop")

    def test_source_selector_shows_audio_and_subtitle_markers_from_filename(self):
        client = mock.Mock()
        client.detail.return_value = {"id": 4576, "title": "Tulsa King S04E09", "media_type": "episode"}
        client.files.return_value = {
            "data": [
                {"id": 1, "ident": "cz-dub", "name": "Tulsa King S04E09 1080p CZ dab.mkv", "size": 1, "resolution": "1080p"},
                {"id": 2, "ident": "cz-sub", "name": "Tulsa King S04E09 1080p CZ tit-ai.mkv", "size": 1, "resolution": "1080p"},
                {"id": 3, "ident": "plain", "name": "Tulsa King S04E09 1080p WEB-DL.mkv", "size": 1, "resolution": "1080p"},
            ],
            "pagination": {"pages": 1},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcgui.Dialog, "select", return_value=-1, create=True) as select, \
             mock.patch.object(addon, "play_video"):
            addon.api_media_select({"media_id": "4576"})
        labels = [item.label for item in select.call_args.args[1]]
        self.assertIn("CZ dabing", labels[0])
        self.assertIn("CZ titulky", labels[1])
        self.assertIn("bez označenia", labels[2])

    def test_enola_movie_selection_presents_all_seven_sources(self):
        client = mock.Mock()
        client.detail.return_value = {"id": 4576, "title": "Enola Holmes 3", "media_type": "movie", "year": 2026}
        client.files.return_value = {
            "data": [
                {"id": index, "ident": "enola-{}".format(index), "name": "Enola {}.mkv".format(index), "size": index, "resolution": "1080p"}
                for index in range(1, 8)
            ],
            "pagination": {"pages": 1},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcgui.Dialog, "select", return_value=6, create=True) as select, \
             mock.patch.object(addon, "play_video") as play:
            addon.api_media_select({"media_id": "4576"})
        self.assertEqual(len(select.call_args.args[1]), 7)
        self.assertEqual(play.call_args.args[0]["ident"], "enola-1")

    def test_canceling_movie_source_selection_does_not_play(self):
        client = mock.Mock()
        client.detail.return_value = {"id": 272158, "title": "Počiatok", "media_type": "movie", "year": 2010}
        client.files.return_value = {
            "data": [
                {"id": 1, "ident": "inception-1", "name": "Inception.mkv", "size": 1},
                {"id": 2, "ident": "inception-2", "name": "Inception 720p.mkv", "size": 1, "resolution": "720p"},
            ],
            "pagination": {"pages": 1},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcgui.Dialog, "select", return_value=-1, create=True), \
             mock.patch.object(addon, "play_video") as play, \
             mock.patch.object(addon.xbmcplugin, "setResolvedUrl") as resolved:
            addon.api_media_select({"media_id": "272158"})
        play.assert_not_called()
        resolved.assert_called_once()

    def test_episode_selection_uses_the_same_source_dialog(self):
        client = mock.Mock()
        client.detail.return_value = {"id": 82913, "title": "The Husband", "media_type": "episode", "year": 2026, "season_number": 1, "episode_number": 1}
        client.files.return_value = {
            "data": [
                {"id": 1, "ident": "episode-1", "name": "episode.mkv", "size": 1, "resolution": "1080p"},
                {"id": 2, "ident": "episode-2", "name": "episode-low.mkv", "size": 1, "resolution": "720p"},
            ],
            "pagination": {"pages": 1},
        }
        with mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcgui.Dialog, "select", return_value=0, create=True), \
             mock.patch.object(addon, "play_video") as play:
            addon.api_media_select({"media_id": "82913"})
        self.assertEqual(play.call_args.args[0]["ident"], "episode-1")

    def test_static_listing_hydrates_missing_overview_for_root_list_item(self):
        client = mock.Mock()
        client.media.return_value = {
            "data": [
                {
                    "id": 4576,
                    "title": "Enola Holmes 3",
                    "display_title": "Enola Holmes 3",
                    "media_type": "movie",
                    "year": 2026,
                    "variant_count": 7,
                }
            ],
            "pagination": {"page": 1, "limit": 50, "total": 1, "pages": 1, "has_more": False},
        }
        client.detail.return_value = {
            "id": 4576,
            "title": "Enola Holmes 3",
            "display_title": "Enola Holmes 3",
            "media_type": "movie",
            "year": 2026,
            "overview": "Český popis Enoly Holmesovej 3.",
            "genres": [{"id": 9648, "name": "Mystery"}],
        }
        captured = []
        with mock.patch.object(addon, "catalog_mode", return_value="static"), \
             mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append((args, kwargs))), \
             mock.patch.object(addon.xbmcplugin, "endOfDirectory"), \
             mock.patch.object(addon.xbmcplugin, "setContent"):
            addon.api_media({"category": "movies"})
        self.assertEqual(client.detail.call_args.args, (4576,))
        self.assertEqual(captured[0][0][2].info[1]["plot"], "Český popis Enoly Holmesovej 3.")
        self.assertEqual(captured[0][0][2].info[1]["plotoutline"], "Český popis Enoly Holmesovej 3.")

    def test_static_listing_keeps_missing_overview_empty_for_skin_fallback(self):
        client = mock.Mock()
        client.media.return_value = {
            "data": [{"id": 99, "title": "No Description", "display_title": "No Description", "media_type": "movie", "year": 2024, "variant_count": 1}],
            "pagination": {"page": 1, "limit": 50, "total": 1, "pages": 1, "has_more": False},
        }
        client.detail.return_value = {"id": 99, "title": "No Description", "media_type": "movie", "overview": None}
        captured = []
        with mock.patch.object(addon, "catalog_mode", return_value="static"), \
             mock.patch.object(addon, "catalog_api", return_value=client), \
             mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append((args, kwargs))), \
             mock.patch.object(addon.xbmcplugin, "endOfDirectory"), \
             mock.patch.object(addon.xbmcplugin, "setContent"):
            addon.api_media({"category": "movies"})
        self.assertEqual(captured[0][0][2].info[1]["plot"], "")

    def test_movie_metadata_has_safe_description_and_art_fallback(self):
        row = {
            "media_type": "movie", "title": "Fixture Movie", "name": "Fixture Movie.mkv",
            "year": 2024, "genre": "unknown", "quality": "1080p", "language": "unknown",
            "audio_type": "unknown", "subtitle_type": "unknown", "size": 100,
        }
        info = addon.build_video_info(row, {}, "Fixture Movie")
        self.assertEqual(info["plot"], "Popis nie je k dispozícii.")
        captured = []
        with mock.patch.object(addon.xbmcplugin, "addDirectoryItem", side_effect=lambda *args, **kwargs: captured.append((args, kwargs))):
            addon.add_api_media({"id": 1, "title": "Fixture Movie", "media_type": "movie", "year": 2024, "versions": 1, "genres": []})
        self.assertTrue(captured[0][0][2].art["poster"].endswith("icon.png"))

    def test_api_movie_detail_rejects_malformed_files_response(self):
        client = mock.Mock()
        client.detail.return_value = {"id": 1, "title": "Fixture Movie", "media_type": "movie"}
        client.files.return_value = {"data": ["not-a-file"]}
        with mock.patch.object(addon, "catalog_api", return_value=client):
            with mock.patch.object(addon.xbmcplugin, "endOfDirectory") as end_directory:
                addon.api_media_detail({"media_id": "1"})
        self.assertEqual(end_directory.call_args.kwargs, {"succeeded": False})

    def test_local_index_search_is_partial_case_and_punctuation_tolerant(self):
        with mock.patch.object(catalog_store, "DB_PATH", str(PROFILE_ROOT / "local-search" / "catalog.db")):
            local_store = catalog_store.AtlasStore()
            local_store.replace_items(
                [
                    metadata.parse_item(
                        {"ident": "fixture-inception", "name": "Inception 2010 1080p AV1 10Bit DKong.mkv", "type": "mkv", "category": "video"},
                        0,
                    ),
                    metadata.parse_item(
                        {"ident": "fixture-zena", "name": "Žena 2025 1080p.mkv", "type": "mkv", "category": "video"},
                        1,
                    ),
                ],
                {"catalog": {"catalog_key": "movie", "index_version": 5}},
            )
            for query in ("Inception", "inception 2010", "Inception: 2010", "DKong", "Zena", "2025"):
                rows, has_more = local_store.query_items({"q": query}, limit=10)
                self.assertFalse(has_more, query)
                self.assertIn("fixture-inception" if query != "Zena" and query != "2025" else "fixture-zena", [row["ident"] for row in rows], query)


if __name__ == "__main__":
    unittest.main()
