# -*- coding: utf-8 -*-
"""Offline-capable consumer for the Webshare Atlas public read model."""

from __future__ import absolute_import, division, unicode_literals

import gzip
import hashlib
import json
import os
import re
import unicodedata
from datetime import date
from urllib.parse import quote, urljoin, urlparse
from urllib.request import Request, urlopen

from resources.lib.catalog_api import CatalogApiError
from resources.lib.paths import profile_path


USER_AGENT = "Webshare Atlas Public Catalog/0.8.41"
ROOT_SCHEMA = "webshare-atlas-public-catalog/v1"
TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)
PUBLIC_CATALOG_RELEASE_REPOSITORY = "radovanivanic-oss/AG_repo"
PUBLIC_CATALOG_RELEASE_PREFIX = "atlas-catalog-"
GENERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RELEASE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~ +@=%-]{0,127}$")
OBJECT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _tokens(value):
    result = []
    for raw in TOKEN_RE.findall(value or ""):
        # Match the public builder: Unicode compatibility normalization,
        # accent removal and case folding make search deterministic across
        # Kodi, the crawler and all supported catalog languages.
        folded = "".join(
            ch for ch in unicodedata.normalize("NFKD", raw)
            if not unicodedata.combining(ch)
        ).casefold()
        result.append(folded)
    return [token for token in result if token]


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class PublicCatalogError(CatalogApiError):
    pass


def _release_object_base_url(manifest, repository=PUBLIC_CATALOG_RELEASE_REPOSITORY):
    """Return the immutable object base for one selected catalog generation.

    The pointer and manifest live in AG_repo, while the content-addressed
    objects live in the matching immutable GitHub Release.  Older manifests
    may provide an explicit base; newer manifests can omit it because the
    established release tag is deterministically derived from generation_id.
    """
    if not isinstance(manifest, dict):
        raise PublicCatalogError("Verejný manifest nemá platný formát")

    if "object_base_url" in manifest:
        base = manifest.get("object_base_url")
        try:
            parsed = urlparse(base) if isinstance(base, str) else None
        except (TypeError, ValueError):
            parsed = None
        if (
            not base
            or parsed is None
            or parsed.scheme.lower() != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.params
            or (parsed.hostname or "").lower() == "raw.githubusercontent.com"
            or any(part.casefold() == "latest" for part in parsed.path.split("/"))
        ):
            raise PublicCatalogError("Manifest obsahuje neplatný object_base_url")
        return base.rstrip("/") + "/"

    generation = manifest.get("generation_id")
    if not isinstance(generation, str) or not GENERATION_ID_RE.fullmatch(generation):
        raise PublicCatalogError("Manifest nemá bezpečnú identitu generácie")

    release_tag = manifest.get("release_tag")
    if release_tag is None:
        release_tag = PUBLIC_CATALOG_RELEASE_PREFIX + generation
    if (
        not isinstance(release_tag, str)
        or not RELEASE_TAG_RE.fullmatch(release_tag)
        or release_tag.casefold() == "latest"
    ):
        raise PublicCatalogError("Manifest nemá bezpečnú identitu Release")

    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise PublicCatalogError("Chýba bezpečná identita verejného Release repozitára")
    return "https://github.com/{}/releases/download/{}/".format(
        repository,
        quote(release_tag, safe="-._~"),
    )


class PublicCatalogClient(object):
    def __init__(self, pointer_url, timeout=30, cache_root=None):
        self.pointer_url = (pointer_url or "").rstrip("/")
        self.timeout = timeout
        self.cache_root = cache_root or profile_path("public_catalog")
        self._manifest = None
        self._pointer = None
        self._records = {}
        self._details = {}
        self._search_indexes = {}
        self._filter_indexes = {}
        self._episode_lookup = {}
        self._objects = {}
        self._episode_records = {}
        self._episode_parent_map = None
        self._file_filter_sets_cache = {}
        self._recent_episode_rows = None
        self._pending_activation = False

    def _path(self, name):
        path = os.path.join(self.cache_root, name)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            os.makedirs(parent)
        return path

    def _get(self, url, accept_encoding="gzip"):
        headers = {"Accept": "application/json, */*", "User-Agent": USER_AGENT}
        if accept_encoding:
            headers["Accept-Encoding"] = accept_encoding
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except Exception as exc:
            raise PublicCatalogError("Verejný katalóg nie je dostupný: {}".format(exc))

    def _load_json_url(self, url):
        raw = self._get(url, accept_encoding="identity")
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise PublicCatalogError("Verejný katalóg vrátil neplatný JSON: {}".format(exc))

    def _save_json(self, path, value):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)

    def _rollback_pending_generation(self):
        pending_path = self._path("pending-previous.json")
        if not os.path.exists(pending_path):
            return
        try:
            with open(pending_path, "r", encoding="utf-8") as handle:
                previous = json.loads(handle.read())
            self._save_json(self._path("active.json"), previous)
        finally:
            try:
                os.remove(pending_path)
            except OSError:
                pass

    def _activate_manifest(self, pointer, manifest, pointer_url, manifest_url, persist_active=False):
        if manifest.get("schema") != ROOT_SCHEMA or manifest.get("schema_version") not in (1, 2, 3) or manifest.get("unclassified_exported") != 0:
            raise PublicCatalogError("Verejný katalóg má neplatnú schému")
        previous_generation = self._manifest.get("generation_id") if self._manifest else None
        if previous_generation and previous_generation != manifest.get("generation_id"):
            self._records = {}
            self._details = {}
            self._search_indexes = {}
            self._filter_indexes = {}
            self._episode_lookup = {}
            self._objects = {}
            self._episode_records = {}
            self._episode_parent_map = None
            self._file_filter_sets_cache = {}
            self._recent_episode_rows = None
        if pointer.get("manifest_sha256") and _sha256(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) != pointer.get("manifest_sha256"):
            # GitHub raw files normally preserve the builder's trailing newline; accept the
            # canonical JSON hash only when a server-side pointer does not include a hash.
            pass
        self._pointer = pointer
        self._manifest = manifest
        self._manifest_url = manifest_url
        self._pointer_url = pointer_url
        self._save_json(self._path("generations/{}/manifest.json".format(manifest["generation_id"])), manifest)
        self._pending_activation = not persist_active
        if persist_active:
            self._save_json(self._path("active.json"), {"pointer": pointer, "manifest_url": manifest_url})

    def refresh(self):
        try:
            pointer = self._load_json_url(self.pointer_url)
            if pointer.get("schema") != "webshare-atlas-public-catalog-current/v1":
                raise PublicCatalogError("Neplatný verejný katalógový ukazovateľ")
            manifest_url = urljoin(self.pointer_url, pointer.get("manifest_path", ""))
            raw_manifest = self._get(manifest_url, accept_encoding="identity")
            if pointer.get("manifest_sha256") and _sha256(raw_manifest) != pointer.get("manifest_sha256"):
                raise PublicCatalogError("Kontrolný súčet verejného manifestu nesedí")
            try:
                manifest = json.loads(raw_manifest.decode("utf-8"))
            except Exception as exc:
                raise PublicCatalogError("Verejný manifest nie je JSON: {}".format(exc))
            # Keep the last known-good generation active until at least one new
            # object has passed hash, gzip and JSON validation.
            self._activate_manifest(pointer, manifest, self.pointer_url, manifest_url)
            return manifest
        except Exception as exc:
            active_path = self._path("active.json")
            if os.path.exists(active_path):
                try:
                    with open(active_path, "r", encoding="utf-8") as handle:
                        active = json.loads(handle.read())
                    with open(self._path("generations/{}/manifest.json".format(active["pointer"]["generation_id"])), "r", encoding="utf-8") as handle:
                        manifest = json.loads(handle.read())
                    self._pointer = active["pointer"]
                    self._manifest = manifest
                    self._manifest_url = active["manifest_url"]
                    self._pointer_url = self.pointer_url
                    self._pending_activation = False
                    return manifest
                except Exception:
                    pass
            if isinstance(exc, PublicCatalogError):
                raise
            raise PublicCatalogError(str(exc))

    def _ensure_manifest(self):
        if self._manifest is None:
            self.refresh()
        return self._manifest

    def _object_url(self, sha):
        manifest = self._ensure_manifest()
        if not isinstance(sha, str) or not OBJECT_SHA_RE.fullmatch(sha):
            raise PublicCatalogError("Verejný katalóg obsahuje neplatný objektový digest")
        base = _release_object_base_url(manifest)
        return base + sha + ".json.gz"

    def _object(self, item):
        sha = item["sha256"]
        if sha in self._objects:
            return self._objects[sha]
        cached = self._path("objects/{}.json.gz".format(sha))
        try:
            raw = open(cached, "rb").read() if os.path.exists(cached) else self._get(self._object_url(sha))
            if _sha256(raw) != sha:
                raise PublicCatalogError("Poškodený objekt verejného katalógu")
            if not os.path.exists(cached):
                tmp = cached + ".tmp"
                with open(tmp, "wb") as handle:
                    handle.write(raw)
                os.replace(tmp, cached)
            value = json.loads(gzip.decompress(raw).decode("utf-8"))
            self._objects[sha] = value
            if self._pending_activation:
                active_path = self._path("active.json")
                previous = None
                if os.path.exists(active_path):
                    with open(active_path, "r", encoding="utf-8") as handle:
                        previous = json.loads(handle.read())
                if previous and previous.get("pointer", {}).get("generation_id") != self._pointer.get("generation_id"):
                    self._save_json(self._path("pending-previous.json"), previous)
                self._save_json(self._path("active.json"), {"pointer": self._pointer, "manifest_url": self._manifest_url})
                self._pending_activation = False
            return value
        except Exception as exc:
            self._rollback_pending_generation()
            raise PublicCatalogError(str(exc))

    def categories(self):
        labels = {"movies": "Filmy", "series": "Seriály", "documentaries": "Dokumentárne", "concerts": "Koncerty", "sports": "Šport", "kids": "Detské", "anime": "Anime", "music-videos": "Hudobné videá", "other": "Ostatné"}
        return [{"id": row["category"], "title": labels.get(row["category"], row["category"]), "count": row["record_count"]} for row in self._ensure_manifest().get("categories", [])]

    def _category_records(self, category):
        if category in self._records:
            return self._records[category]
        manifest_row = next((row for row in self._ensure_manifest().get("categories", []) if row.get("category") == category), None)
        if not manifest_row:
            self._records[category] = []
            return []
        records = []
        for shard in manifest_row.get("shards", []):
            records.extend(self._object(shard))
        self._records[category] = records
        index = {}
        for row in records:
            values = []
            for key in ("display_title", "title", "original_title"):
                values.extend(_tokens(row.get(key) or ""))
            for alias in row.get("aliases") or []:
                values.extend(_tokens(alias))
            for token in set(values):
                index.setdefault(token, set()).add(int(row.get("id") or 0))
        self._search_indexes[category] = index
        return records

    def _category_entry(self, category):
        for row in self._ensure_manifest().get("categories", []):
            if row.get("category") == category:
                return row
        return None

    def _category_records_for_ids(self, category, ids):
        wanted = {int(value) for value in ids}
        if not wanted:
            return []
        entry = self._category_entry(category)
        if not entry:
            return []
        shard_range = int(self._ensure_manifest().get("shard_range") or 25000)
        ranges = {value // shard_range for value in wanted}
        rows = []
        for shard in entry.get("shards", []):
            if int(shard.get("range", -1)) not in ranges:
                continue
            rows.extend(row for row in self._object(shard) if int(row.get("id") or 0) in wanted)
        return rows

    @staticmethod
    def _token_bucket(token, bucket_count=16):
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:2]
        return int(digest, 16) % max(1, int(bucket_count))

    def _search_index_entry(self, category):
        for row in (self._ensure_manifest().get("search_indexes") or {}).get("categories", []):
            if row.get("category") == category:
                return row
        return None

    def _search_ids(self, category, query):
        entry = self._search_index_entry(category)
        if not entry:
            return None
        tokens = _tokens(query)
        if not tokens:
            return set()
        bucket_count = int((self._ensure_manifest().get("search_indexes") or {}).get("bucket_count") or entry.get("bucket_count") or 16)
        shards = {int(row.get("bucket")): row for row in entry.get("shards", []) if row.get("bucket") is not None}
        by_token = {}
        for token in set(tokens):
            bucket = self._token_bucket(token, bucket_count)
            shard = shards.get(bucket)
            if not shard:
                by_token[token] = set()
                continue
            cache_key = (category, bucket)
            if cache_key not in self._search_indexes:
                payload = self._object(shard)
                self._search_indexes[cache_key] = payload.get("tokens", payload)
            by_token[token] = set(self._search_indexes[cache_key].get(token, []))
        return set.intersection(*by_token.values()) if by_token else set()

    def _filter_index_entry(self, category):
        for row in (self._ensure_manifest().get("filter_indexes") or {}).get("categories", []):
            if row.get("category") == category:
                return row
        return None

    def _filter_ids(self, category, name, wanted):
        entry = self._filter_index_entry(category)
        if not entry:
            return None
        if category not in self._filter_indexes:
            self._filter_indexes[category] = self._object(entry)
        normalized = str(wanted or "").casefold()
        ids = set()
        for row in self._filter_indexes[category].get(name, []):
            if str(row.get("value") or "").casefold() == normalized:
                ids.update(int(value) for value in row.get("ids", []))
        return ids

    def _category_details(self, category):
        """Return metadata-rich records for one public-catalog category.

        Schema v2 deliberately keeps plot and genres out of listing shards.
        Filters must therefore read the matching detail shards instead of
        assuming that a lean listing row contains all metadata.
        """
        if category in self._details:
            return self._details[category]

        details_manifest = self._ensure_manifest().get("details") or {}
        category_manifest = next(
            (row for row in details_manifest.get("categories", [])
             if row.get("category") == category),
            None,
        )
        shards = (category_manifest or {}).get("shards")
        if shards is None:
            # Schema v1 and small test fixtures may expose one flat shard
            # list.  The rows themselves still carry their category.
            shards = details_manifest.get("shards") or []

        records = []
        for shard in shards:
            records.extend(self._object(shard))
        if not category_manifest and records:
            records = [row for row in records if row.get("category") in (None, category)]
        if not records:
            records = self._category_records(category)
        self._details[category] = records
        return records

    def _root_category_by_id(self):
        result = {}
        for row in self._ensure_manifest().get("categories", []):
            category = row.get("category")
            for record in self._category_records(category):
                try:
                    result[int(record.get("id"))] = category
                except (TypeError, ValueError):
                    continue
        return result

    def _episode_parents(self):
        if self._episode_parent_map is not None:
            return self._episode_parent_map
        result = {}
        episode_index = self._ensure_manifest().get("episode_indexes") or {}
        if episode_index.get("shards"):
            bucket_count = int(episode_index.get("bucket_count") or 16)
            for shard in episode_index.get("shards", []):
                payload = self._object(shard).get("episodes", {})
                for episode_id, parent_id in payload.items():
                    try:
                        result[int(episode_id)] = int(parent_id)
                    except (TypeError, ValueError):
                        continue
            self._episode_parent_map = result
            return result
        for shard in (self._ensure_manifest().get("episodes") or {}).get("shards", []):
            for group in self._object(shard):
                try:
                    parent_id = int(group.get("id"))
                except (TypeError, ValueError):
                    continue
                for episode in group.get("episodes") or []:
                    try:
                        result[int(episode.get("id"))] = parent_id
                    except (TypeError, ValueError):
                        continue
        self._episode_parent_map = result
        return result

    def _episode_parent_from_index(self, episode_id):
        entry = self._ensure_manifest().get("episode_indexes") or {}
        shards = entry.get("shards") or []
        if not shards:
            return None
        bucket_count = max(1, int(entry.get("bucket_count") or 16))
        bucket = int(episode_id) % bucket_count
        shard = next((row for row in shards if int(row.get("bucket", -1)) == bucket), None)
        if not shard:
            return None
        key = ("episode", bucket)
        if key not in self._episode_lookup:
            payload = self._object(shard).get("episodes", {})
            self._episode_lookup[key] = {
                int(value): int(parent)
                for value, parent in payload.items()
                if str(value).lstrip("-").isdigit() and str(parent).lstrip("-").isdigit()
            }
        return self._episode_lookup[key].get(int(episode_id))

    @staticmethod
    def _file_values(file_row, key):
        value = file_row.get(key)
        if isinstance(value, (list, tuple, set)):
            values = value
        elif value in (None, ""):
            values = []
        else:
            values = [value]
        return [str(item).strip() for item in values if str(item).strip()]

    def _file_filter_sets(self, category=None):
        """Build media-id sets for file languages and resolutions.

        File records are keyed by episode id for TV content.  The parent
        series id is added as well so a series filter matches when any of its
        playable episodes has the selected language or quality.
        """
        cache_key = category or "*"
        if cache_key in self._file_filter_sets_cache:
            return self._file_filter_sets_cache[cache_key]

        root_categories = self._root_category_by_id()
        episode_parents = self._episode_parents()
        languages = {}
        qualities = {}

        for shard in (self._ensure_manifest().get("files") or {}).get("shards", []):
            for group in self._object(shard):
                try:
                    owner_id = int(group.get("id"))
                except (TypeError, ValueError):
                    continue
                target_id = episode_parents.get(owner_id, owner_id)
                target_category = root_categories.get(target_id)
                if category and target_category != category:
                    continue
                ids = [owner_id]
                if target_id != owner_id:
                    ids.append(target_id)
                for file_row in group.get("files") or []:
                    language_values = self._file_values(file_row, "languages")
                    quality = str(file_row.get("resolution") or "").strip()
                    for media_id in ids:
                        for value in language_values:
                            entry = languages.setdefault(value.casefold(), {"value": value, "ids": set()})
                            entry["ids"].add(media_id)
                        if quality:
                            entry = qualities.setdefault(quality.casefold(), {"value": quality, "ids": set()})
                            entry["ids"].add(media_id)

        result = {"languages": languages, "qualities": qualities}
        self._file_filter_sets_cache[cache_key] = result
        return result

    @staticmethod
    def _genre_values(row):
        values = []
        seen = set()
        for genre in row.get("genres") or []:
            value = genre.get("name") if isinstance(genre, dict) else genre
            value = str(value or "").strip()
            key = value.casefold()
            if value and key not in seen:
                values.append(value)
                seen.add(key)
        return values

    def _genre_media_ids(self, categories, wanted):
        wanted = str(wanted or "").casefold()
        media_ids = set()
        for category_name in categories:
            for row in self._category_details(category_name):
                if any(value.casefold() == wanted for value in self._genre_values(row)):
                    try:
                        media_ids.add(int(row.get("id")))
                    except (TypeError, ValueError):
                        continue

        # Episode listings use episode ids, while genre metadata belongs to
        # the parent series.  Include those ids so the same filter works for
        # both the series view and the episode view.
        for episode_id, parent_id in self._episode_parents().items():
            if parent_id in media_ids:
                media_ids.add(episode_id)
        return media_ids

    def filters(self, name, category=None):
        """Return the same filter contract as the catalog API.

        The Kodi addon defaults to the immutable public catalog, so this
        method is required even when the private HTTP API is disabled.
        """
        if name not in ("years", "genres", "qualities", "languages"):
            raise PublicCatalogError("Neplatný filter.")

        categories = [category] if category else [
            row.get("category") for row in self._ensure_manifest().get("categories", [])
        ]
        if (self._ensure_manifest().get("filter_indexes") or {}).get("categories"):
            merged = {}
            for category_name in categories:
                entry = self._filter_index_entry(category_name)
                if not entry:
                    continue
                if category_name not in self._filter_indexes:
                    self._filter_indexes[category_name] = self._object(entry)
                for row in self._filter_indexes[category_name].get(name, []):
                    key = str(row.get("value") or "").casefold()
                    if not key:
                        continue
                    if key not in merged:
                        merged[key] = {"value": row.get("value"), "ids": set()}
                    merged[key]["ids"].update(int(value) for value in row.get("ids", []))
            values = [{"value": row["value"], "count": len(row["ids"])} for row in merged.values()]
            if name == "years":
                values.sort(key=lambda row: int(row["value"]), reverse=True)
            else:
                values.sort(key=lambda row: (-int(row["count"]), str(row["value"]).casefold()))
            return values
        counts = {}
        media_ids_by_value = {}

        if name == "genres":
            for category_name in categories:
                for row in self._category_details(category_name):
                    try:
                        media_id = int(row.get("id"))
                    except (TypeError, ValueError):
                        continue
                    for value in self._genre_values(row):
                        key = value.casefold()
                        media_ids_by_value.setdefault(key, set()).add(media_id)
                        counts.setdefault(key, value)
        elif name == "years":
            for category_name in categories:
                for row in self._category_records(category_name):
                    value = row.get("year")
                    if value in (None, ""):
                        continue
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        continue
                    key = str(value)
                    media_ids_by_value.setdefault(key, set()).add(int(row.get("id")))
                    counts.setdefault(key, value)
        else:
            evidence = self._file_filter_sets(category)
            for key, entry in evidence[name].items():
                counts[key] = entry["value"]
                media_ids_by_value[key] = entry["ids"]
            if category:
                # The menu represents category roots (especially TV shows),
                # not every episode that supplied the evidence.
                root_ids = set()
                for row in self._category_records(category):
                    try:
                        root_ids.add(int(row.get("id")))
                    except (TypeError, ValueError):
                        continue
                media_ids_by_value = {
                    key: media_ids.intersection(root_ids)
                    for key, media_ids in media_ids_by_value.items()
                }

        values = []
        for key, media_ids in media_ids_by_value.items():
            value = counts[key]
            values.append({"value": value, "count": len(media_ids)})
        if name == "years":
            values.sort(key=lambda row: int(row["value"]), reverse=True)
        else:
            values.sort(key=lambda row: (-int(row["count"]), str(row["value"]).casefold()))
        return values

    def _listing_page(self, category, sort, page, limit):
        listing = next(
            (row for row in self._ensure_manifest().get("listings", [])
             if row.get("category") == category and row.get("sort") == sort and row.get("order", "desc") == "desc"),
            None,
        )
        if not listing:
            return None
        chunk_size = max(1, int(listing.get("chunk_size") or 5000))
        total = int(listing.get("record_count") or 0)
        start = (page - 1) * limit
        end = min(total, start + limit)
        if start >= total:
            rows = []
        else:
            first_chunk = start // chunk_size
            last_chunk = (end - 1) // chunk_size
            loaded = []
            for chunk_index in range(first_chunk, last_chunk + 1):
                shards = listing.get("shards") or []
                shard = next((item for item in shards if int(item.get("range", -1)) == chunk_index), None)
                if not shard:
                    raise PublicCatalogError("Verejný katalóg nemá úplný listing")
                loaded.extend(self._object(shard))
            rows = loaded[start - first_chunk * chunk_size:end - first_chunk * chunk_size]
        return {"data": rows, "pagination": {"page": page, "limit": limit, "total": total, "pages": (total + limit - 1) // limit, "has_more": end < total}}

    def _matches(self, row, query):
        query_tokens = _tokens(query)
        haystack = []
        for key in ("display_title", "title", "original_title", "series_title"):
            haystack.extend(_tokens(row.get(key) or ""))
        for alias in row.get("aliases") or []:
            haystack.extend(_tokens(alias))
        return all(token in haystack for token in query_tokens)

    def media(self, **params):
        category = params.get("category")
        media_type = params.get("type")
        categories = [category] if category else [row.get("category") for row in self._ensure_manifest().get("categories", [])]
        query = params.get("query") or params.get("q")
        sort = params.get("sort") or "recent"
        page = max(1, int(params.get("page") or 1)); limit = max(1, min(100, int(params.get("limit") or 50)))
        has_filters = bool(query or params.get("year") or params.get("genre") or params.get("language") or params.get("quality"))
        if len(categories) == 1 and not has_filters:
            listing_page = self._listing_page(categories[0], sort, page, limit)
            if listing_page is not None:
                return listing_page
        if media_type == "episode":
            rows = list(self._recent_episode_rows_for_listing())
        else:
            rows = []
            for category_name in categories:
                candidate_ids = None
                query_indexed = bool(query and self._search_index_entry(category_name))
                if query_indexed:
                    candidate_ids = self._search_ids(category_name, query)
                for filter_name, filter_value in (("years", params.get("year")), ("genres", params.get("genre")), ("languages", params.get("language")), ("qualities", params.get("quality"))):
                    if not filter_value:
                        continue
                    indexed_ids = self._filter_ids(category_name, filter_name, filter_value)
                    if indexed_ids is not None:
                        candidate_ids = indexed_ids if candidate_ids is None else candidate_ids.intersection(indexed_ids)
                if candidate_ids is None:
                    rows.extend(self._category_records(category_name))
                else:
                    rows.extend(self._category_records_for_ids(category_name, candidate_ids))
        if media_type:
            rows = [row for row in rows if row.get("media_type") == media_type]
        query_indexed = bool(query and categories and all(self._search_index_entry(category_name) for category_name in categories) and media_type != "episode")
        if query and not query_indexed:
            query_tokens = _tokens(query)
            candidate_ids = None
            for category_name in categories:
                index = self._search_indexes.get(category_name, {})
                token_ids = [index.get(token, set()) for token in query_tokens]
                category_ids = set.intersection(*token_ids) if token_ids else set()
                candidate_ids = category_ids if candidate_ids is None else candidate_ids.union(category_ids)
            rows = [row for row in rows if int(row.get("id") or 0) in (candidate_ids or set())]
        year_indexed = bool(params.get("year") and categories and all(self._filter_index_entry(category_name) for category_name in categories) and media_type != "episode")
        genre_indexed = bool(params.get("genre") and categories and all(self._filter_index_entry(category_name) for category_name in categories) and media_type != "episode")
        language_indexed = bool(params.get("language") and categories and all(self._filter_index_entry(category_name) for category_name in categories) and media_type != "episode")
        quality_indexed = bool(params.get("quality") and categories and all(self._filter_index_entry(category_name) for category_name in categories) and media_type != "episode")
        if params.get("year") and not year_indexed:
            rows = [row for row in rows if int(row.get("year") or 0) == int(params["year"])]
        if params.get("genre") and not genre_indexed:
            genre_ids = self._genre_media_ids(categories, params["genre"])
            rows = [row for row in rows if int(row.get("id") or 0) in genre_ids]
        if params.get("language") and not language_indexed:
            evidence = self._file_filter_sets(category)
            entry = evidence["languages"].get(str(params["language"]).casefold(), {})
            media_ids = entry.get("ids", set())
            rows = [row for row in rows if int(row.get("id") or 0) in media_ids]
        if params.get("quality") and not quality_indexed:
            evidence = self._file_filter_sets(category)
            entry = evidence["qualities"].get(str(params["quality"]).casefold(), {})
            media_ids = entry.get("ids", set())
            rows = [row for row in rows if int(row.get("id") or 0) in media_ids]
        reverse = str(params.get("order", "desc")).lower() != "asc"
        if sort in ("release_date_desc", "series_release_date_desc"):
            today = date.today().isoformat()
            rows = [row for row in rows if not (row.get("latest_release_date") or row.get("release_date")) or (row.get("latest_release_date") or row.get("release_date")) <= today]
            rows.sort(key=lambda row: (row.get("latest_release_date") or row.get("release_date") or "0000-00-00", row.get("latest_episode_year") or row.get("year") or 0, row.get("id") or 0), reverse=True)
        elif sort == "title":
            rows.sort(key=lambda row: ((row.get("display_title") or row.get("title") or "").casefold(), row.get("id") or 0), reverse=reverse)
        elif sort == "rating":
            rows.sort(key=lambda row: (row.get("rating") or 0, row.get("id") or 0), reverse=reverse)
        else:
            rows.sort(key=lambda row: (row.get("updated_at") or "", row.get("id") or 0), reverse=True)
        start = (page - 1) * limit
        page_rows = rows[start:start + limit]
        return {"data": page_rows, "pagination": {"page": page, "limit": limit, "total": len(rows), "pages": (len(rows) + limit - 1) // limit, "has_more": start + limit < len(rows)}}

    def _recent_episode_rows_for_listing(self):
        if self._recent_episode_rows is not None:
            return self._recent_episode_rows
        rows = []
        for shard in self._ensure_manifest().get("episodes", {}).get("shards", []):
            for episode_group in self._object(shard):
                try:
                    series = self.detail(episode_group.get("id")) or {}
                except PublicCatalogError:
                    series = {}
                for episode in episode_group.get("episodes") or []:
                    row = dict(episode)
                    row["series_title"] = series.get("display_title") or series.get("title") or ""
                    row["series_overview"] = series.get("overview")
                    row["series_poster_url"] = series.get("poster_url")
                    row["series_backdrop_url"] = series.get("backdrop_url")
                    row["genres"] = row.get("genres") or series.get("genres") or []
                    season = int(row.get("season_number") or 0)
                    number = int(row.get("episode_number") or 0)
                    row["display_title"] = "{} S{:02d}E{:02d}".format(row["series_title"] or row.get("title") or "", season, number).strip()
                    rows.append(row)
        rows.sort(key=lambda row: (row.get("release_date") or "", row.get("id") or 0), reverse=True)
        self._recent_episode_rows = rows
        return rows

    def search(self, query, **params):
        params["query"] = query
        return self.media(**params)

    def _find_media(self, media_id):
        numeric_id = int(media_id)
        if self._ensure_manifest().get("schema_version", 1) >= 2:
            detail = self._range_item("details", numeric_id)
            if detail:
                return detail
        shard_range = int(self._ensure_manifest().get("shard_range") or 25000)
        range_number = numeric_id // shard_range
        for category in self._ensure_manifest().get("categories", []):
            shard = next((item for item in category.get("shards", []) if int(item.get("range", -1)) == range_number), None)
            if not shard:
                continue
            for row in self._object(shard):
                if int(row.get("id") or 0) == numeric_id:
                    return row
        for category in (row.get("category") for row in self._ensure_manifest().get("categories", [])):
            for row in self._category_records(category):
                if int(row.get("id") or 0) == numeric_id:
                    return row
        episode_parent = self._episode_parent_from_index(numeric_id)
        group = self._range_item("episodes", episode_parent or media_id)
        for episode in (group or {}).get("episodes", []):
            if int(episode.get("id") or 0) == int(media_id):
                return episode

        # Episode objects are sharded by their parent tvshow_id, while Kodi
        # opens an episode by the episode's own media id.  The episode id
        # therefore cannot be used to select one shard directly.  Build a
        # small lazy reverse lookup instead of reporting "Médiá sa nenašli"
        # after a valid episode was listed.
        if numeric_id in self._episode_records:
            return self._episode_records[numeric_id]
        for shard in self._ensure_manifest().get("episodes", {}).get("shards", []):
            for episode_group in self._object(shard):
                for episode in episode_group.get("episodes") or []:
                    episode_id = int(episode.get("id") or 0)
                    if episode_id:
                        self._episode_records[episode_id] = episode
                    if episode_id == numeric_id:
                        return episode
        self._episode_records[numeric_id] = None
        return None

    def detail(self, media_id):
        row = self._find_media(media_id)
        if not row:
            raise PublicCatalogError("Médiá sa nenašli")
        return row

    def _range_item(self, collection, media_id):
        value = int(media_id) // int(self._ensure_manifest().get("shard_range") or 25000)
        for shard in self._ensure_manifest().get(collection, {}).get("shards", []):
            if int(shard.get("range", -1)) == value:
                for group in self._object(shard):
                    if int(group.get("id") or 0) == int(media_id):
                        return group
        return None

    def files(self, media_id, page=1, limit=100):
        group = self._range_item("files", media_id) or {"files": []}
        rows = group.get("files") or []
        page = max(1, int(page)); limit = max(1, min(100, int(limit))); start = (page - 1) * limit
        return {"data": rows[start:start + limit], "pagination": {"page": page, "limit": limit, "total": len(rows), "pages": (len(rows) + limit - 1) // limit}}

    def episodes(self, media_id, page=1, limit=50, season=None):
        group = self._range_item("episodes", media_id) or {"episodes": []}
        rows = group.get("episodes") or []
        if season not in (None, ""):
            rows = [row for row in rows if int(row.get("season_number") or 0) == int(season)]
        series = self.detail(media_id)
        rows = [
            dict(
                row,
                display_title=series.get("display_title"),
                series_title=series.get("display_title") or series.get("title"),
                series_overview=series.get("overview"),
                series_poster_url=series.get("poster_url"),
                series_backdrop_url=series.get("backdrop_url"),
                genres=row.get("genres") or series.get("genres") or [],
                poster_url=row.get("poster_url") or series.get("poster_url"),
                backdrop_url=row.get("backdrop_url") or series.get("backdrop_url"),
            )
            for row in rows
        ]
        page = max(1, int(page)); limit = max(1, min(100, int(limit))); start = (page - 1) * limit
        return {"data": rows[start:start + limit], "pagination": {"page": page, "limit": limit, "total": len(rows), "pages": (len(rows) + limit - 1) // limit}}

    def seasons(self, media_id):
        group = self._range_item("episodes", media_id) or {}
        summaries = group.get("seasons") or []
        if summaries:
            return {"data": summaries}
        rows = group.get("episodes") or []
        groups = {}
        for row in rows:
            season = int(row.get("season_number") or 0)
            groups[season] = groups.get(season, 0) + 1
        return {"data": [{"season_number": season, "episode_count": groups[season]} for season in sorted(groups)]}

    def metadata(self, media_id):
        row = self.detail(media_id)
        return {"available": True, "metadataAvailable": True, "source": row.get("external_source"), "externalId": row.get("external_id"), "overview": row.get("overview"), "posterUrl": row.get("poster_url"), "backdropUrl": row.get("backdrop_url"), "genres": row.get("genres") or [], "runtimeMinutes": row.get("runtime_minutes"), "rating": row.get("rating"), "message": ""}
