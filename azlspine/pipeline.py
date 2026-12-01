"""One-shot pipeline: version check -> incremental download -> unpack -> index.json."""

import hashlib
import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import config
from .net import (
    HashEntry,
    HttpDownloader,
    VersionInfo,
    fetch_versions,
    normalize_cdn_urls,
    parse_hash_list,
)
from .sharecfg import NameCatalog, ShareCfgTable
from .unpack import read_spine_dir, unpack_spine_bundle

SKIN_TABLE_KEYS = ("name", "prefab", "painting", "ship_group", "group_index")
SHIP_TABLE_KEYS = ("name",)

INDEX_NAME = "index.json"
MANIFEST_VERSION = 1


def atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` so that an interrupted run never leaves a partial file."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


class PipelineError(RuntimeError):
    pass


@dataclass
class PipelineOptions:
    client: str = config.DEFAULT_CLIENT
    output_dir: Path = config.DEFAULT_OUTPUT_DIR
    cache_dir: Path = config.DEFAULT_CACHE_DIR
    jobs: int = 8
    force: bool = False
    dry_run: bool = False
    keep_cache: bool = True


@dataclass
class RunSummary:
    client: str = ""
    assets_version: str = ""
    updated_skins: int = 0
    reused_skins: int = 0
    adopted_skins: int = 0
    removed_skins: int = 0
    downloaded_files: int = 0
    downloaded_bytes: int = 0
    unmatched: List[str] = field(default_factory=list)
    failures: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class SkinEntry:
    """One skin as recorded in the incremental manifest."""

    skin_key: str
    ship_key: str
    ship_name: str
    skin_name: str
    bundle_md5: str
    spines: List[Dict[str, object]] = field(default_factory=list)

    def to_json(self) -> Dict[str, object]:
        return {
            "ship": self.ship_key,
            "ship_name": self.ship_name,
            "skin_name": self.skin_name,
            "bundle_md5": self.bundle_md5,
            "spines": self.spines,
        }

    @classmethod
    def from_json(cls, skin_key: str, data: Dict[str, object]) -> "SkinEntry":
        return cls(
            skin_key=skin_key,
            ship_key=str(data.get("ship") or ""),
            ship_name=str(data.get("ship_name") or ""),
            skin_name=str(data.get("skin_name") or ""),
            bundle_md5=str(data.get("bundle_md5") or ""),
            spines=list(data.get("spines") or []),  # type: ignore[arg-type]
        )


@dataclass
class _PlannedSkin:
    bundle: HashEntry
    skin_key: str
    entry: SkinEntry
    kind: str = "update"


class Organizer:
    """Writes ``<output>/<ship>/<skin>/`` and the index; the manifest lives in the cache."""

    def __init__(self, output_dir: Path, manifest_path: Path) -> None:
        self.output_dir = Path(output_dir)
        self.manifest_path = Path(manifest_path)
        self.entries: Dict[str, SkinEntry] = {}
        self.assets_version = ""
        self.manifest_loaded = False

    # -- manifest ---------------------------------------------------------
    def load_manifest(self) -> None:
        if not self.manifest_path.is_file():
            return
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("version") != MANIFEST_VERSION:
            return
        self.assets_version = str(data.get("assets_version") or "")
        for skin_key, entry in (data.get("skins") or {}).items():
            self.entries[skin_key] = SkinEntry.from_json(skin_key, entry)
        self.manifest_loaded = True

    def save_manifest(self, client: str, assets_version: str) -> None:
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": MANIFEST_VERSION,
            "client": client,
            "assets_version": assets_version,
            "skins": {key: entry.to_json() for key, entry in sorted(self.entries.items())},
        }
        atomic_write(
            self.manifest_path,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )

    # -- files ------------------------------------------------------------
    def skin_dir(self, entry: SkinEntry) -> Path:
        return self.output_dir / entry.ship_key / entry.skin_key

    def write_skin(self, entry: SkinEntry, spines: List[object]) -> None:
        directory = self.skin_dir(entry)
        directory.mkdir(parents=True, exist_ok=True)

        written: List[str] = []
        spine_json: List[Dict[str, object]] = []
        for spine in spines:
            skel_name = spine.skel_name
            atlas_name = spine.atlas_name
            atomic_write(directory / skel_name, spine.skel_data)
            atomic_write(directory / atlas_name, spine.atlas_text.encode("utf-8"))
            written.extend([skel_name, atlas_name])
            pages: List[str] = []
            for page in spine.pages:
                atomic_write(directory / page.name, page.data)
                written.append(page.name)
                pages.append(page.name)
            spine_json.append(
                {"skelName": skel_name, "atlasName": atlas_name, "pages": pages}
            )

        # drop files that are no longer produced by this skin
        keep = set(written)
        for existing in directory.iterdir():
            if existing.is_file() and existing.name not in keep:
                existing.unlink()

        entry.spines = spine_json
        self.entries[entry.skin_key] = entry

    def remove_skin(self, skin_key: str) -> bool:
        entry = self.entries.pop(skin_key, None)
        if entry is None:
            return False
        directory = self.skin_dir(entry)
        if directory.is_dir():
            shutil.rmtree(directory)
        ship_dir = self.output_dir / entry.ship_key
        try:
            next(ship_dir.iterdir())
        except StopIteration:
            ship_dir.rmdir()
        except OSError:
            pass
        return True

    # -- index ------------------------------------------------------------
    def build_index(self) -> Dict[str, object]:
        ships: Dict[str, Dict[str, object]] = {}
        for entry in self.entries.values():
            ship = ships.setdefault(
                entry.ship_key,
                {"chName": entry.ship_name or entry.skin_key, "skins": {}},
            )
            skins = ship["skins"]
            skins[entry.skin_key] = {  # type: ignore[index]
                "chName": entry.skin_name or entry.skin_key,
                "spines": entry.spines,
            }
        for ship in ships.values():
            # sort skins too so the index bytes do not depend on insertion order
            ship["skins"] = {key: ship["skins"][key] for key in sorted(ship["skins"])}
        return {key: ships[key] for key in sorted(ships)}

    def write_index(self) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target = self.output_dir / INDEX_NAME
        atomic_write(
            target,
            json.dumps(self.build_index(), ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
        )
        return target


def human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return "{:.1f} {}".format(size, unit)
        size /= 1024
    return "{:.1f} GB".format(size)


class Pipeline:
    def __init__(self, options: PipelineOptions) -> None:
        self.options = options
        self.config = config.client_config(options.client)
        self.cache_root = Path(options.cache_dir) / self.config.name
        self.bundle_dir = self.cache_root / "bundles"
        self.hash_file = self.cache_root / "hashes.csv"
        self.version_file = self.cache_root / "version.json"
        self.summary = RunSummary(client=self.config.name)

    def log(self, message: str) -> None:
        print(message, flush=True)

    # -- cache helpers ----------------------------------------------------
    def _load_stored_version(self) -> Dict[str, object]:
        if not self.version_file.is_file():
            return {}
        try:
            return json.loads(self.version_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _cached_bundle(self, entry: HashEntry) -> Optional[Path]:
        path = self.bundle_dir / entry.md5
        if path.is_file() and path.stat().st_size == entry.size:
            return path
        return None

    def _manifest_path(self) -> Path:
        """Keep one manifest per output directory, inside the cache."""
        key = str(Path(self.options.output_dir).resolve()).casefold()
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return self.cache_root / "manifests" / (digest + ".json")

    def _save_state(self, version: VersionInfo, hashes_text: str) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        atomic_write(self.hash_file, hashes_text.encode("utf-8"))
        payload = {"client": self.config.name, "version": version.version, "raw": version.raw}
        atomic_write(
            self.version_file,
            (json.dumps(payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8"),
        )

    # -- downloads --------------------------------------------------------
    def _download_all(self, downloader: HttpDownloader, entries: Sequence[HashEntry]) -> None:
        if not entries:
            return
        self.bundle_dir.mkdir(parents=True, exist_ok=True)
        total = len(entries)
        done = 0
        started = time.time()

        def task(entry: HashEntry) -> Tuple[HashEntry, Optional[str]]:
            target = self.bundle_dir / entry.md5
            try:
                downloader.download(entry.resource_path, target, entry.size, entry.md5)
                return entry, None
            except Exception as exc:  # noqa: BLE001 - reported to the user
                return entry, str(exc)

        with ThreadPoolExecutor(max_workers=max(1, self.options.jobs)) as pool:
            futures = [pool.submit(task, entry) for entry in entries]
            for future in as_completed(futures):
                entry, error = future.result()
                done += 1
                if error:
                    self.summary.failures.append((entry.path, error))
                    if len(self.summary.failures) <= 3:
                        self.log("  failed {}: {}".format(entry.path, error))
                else:
                    self.summary.downloaded_files += 1
                    self.summary.downloaded_bytes += entry.size
                if done == total or done % 10 == 0:
                    speed = self.summary.downloaded_bytes / max(time.time() - started, 0.001)
                    self.log(
                        "  downloaded {}/{} ({}, {}/s)".format(
                            done,
                            total,
                            human_bytes(self.summary.downloaded_bytes),
                            human_bytes(speed),
                        )
                    )

    # -- name tables ------------------------------------------------------
    def _build_catalog(self, hashes: Dict[str, HashEntry]) -> NameCatalog:
        skin_entry = hashes.get(config.TABLE_SKIN)
        ship_entry = hashes.get(config.TABLE_SHIP)
        if skin_entry is None or ship_entry is None:
            raise PipelineError(
                "the CDN hash list does not contain the name tables, cannot resolve names"
            )
        skin_path = self._cached_bundle(skin_entry)
        ship_path = self._cached_bundle(ship_entry)
        if skin_path is None or ship_path is None:
            raise PipelineError("name tables are missing from the cache")

        skin_rows = ShareCfgTable.load(skin_path).rows(SKIN_TABLE_KEYS)
        ship_rows = ShareCfgTable.load(ship_path).rows(SHIP_TABLE_KEYS)
        self.log(
            "  parsed {} skins / {} ships from sharecfgdata".format(len(skin_rows), len(ship_rows))
        )
        return NameCatalog(skin_rows, ship_rows)

    # -- planning ---------------------------------------------------------
    def _select_res_entries(self, hashes: Dict[str, HashEntry]) -> List[HashEntry]:
        entries = [
            entry
            for entry in hashes.values()
            if entry.path.startswith(config.SPINE_PREFIX)
            and entry.path.endswith(config.RES_SUFFIX)
        ]
        entries.sort(key=lambda entry: entry.path)
        return entries

    def _skin_files_exist(self, organizer: Organizer, entry: SkinEntry) -> bool:
        directory = organizer.skin_dir(entry)
        if not directory.is_dir():
            return False
        for spine in entry.spines:
            for name in (spine.get("skelName"), spine.get("atlasName")):
                if not name or not (directory / str(name)).is_file():
                    return False
            for page in spine.get("pages") or []:
                if not (directory / str(page)).is_file():
                    return False
        return True

    def _can_reuse(
        self,
        organizer: Organizer,
        existing: Optional[SkinEntry],
        planned: _PlannedSkin,
        assets_version: str,
    ) -> bool:
        if self.options.force or existing is None:
            return False
        if existing.ship_key != planned.entry.ship_key:
            return False
        if not existing.spines or not self._skin_files_exist(organizer, existing):
            return False
        if existing.bundle_md5 == planned.entry.bundle_md5:
            return True
        # adopted entries carry no md5; trust them while the assets version is
        # unchanged, so an existing docs/ tree is never re-downloaded
        return existing.bundle_md5 == "" and organizer.assets_version == assets_version

    def _plan(
        self,
        res_entries: List[HashEntry],
        catalog: NameCatalog,
        organizer: Organizer,
        assets_version: str,
    ) -> Tuple[List[_PlannedSkin], List[HashEntry]]:
        """Decide per skin whether to reuse, adopt or download+unpack it."""
        actions: List[_PlannedSkin] = []
        to_download: List[HashEntry] = []
        for entry in res_entries:
            base = entry.path[len(config.SPINE_PREFIX):][: -len(config.RES_SUFFIX)]
            skin = catalog.match_skin(base)
            if skin is None:
                self.summary.unmatched.append(base)
                continue
            planned = _PlannedSkin(
                bundle=entry,
                skin_key=base,
                entry=SkinEntry(
                    skin_key=base,
                    ship_key=catalog.ship_key(skin),
                    ship_name=catalog.ship_name(skin),
                    skin_name=catalog.skin_name(skin),
                    bundle_md5=entry.md5,
                ),
            )
            existing = organizer.entries.get(base)
            disk_spines: List[Dict[str, object]] = []
            if existing is None and not organizer.manifest_loaded and not self.options.force:
                # no cache: adopt an already unpacked docs/ tree instead of
                # downloading the bundle again
                disk_spines = read_spine_dir(organizer.skin_dir(planned.entry))
            if self._can_reuse(organizer, existing, planned, assets_version):
                planned.kind = "reuse"
            elif disk_spines:
                planned.kind = "adopt"
                planned.entry.spines = disk_spines
                planned.entry.bundle_md5 = ""
            else:
                planned.kind = "update"
                if self._cached_bundle(entry) is None:
                    to_download.append(entry)
            actions.append(planned)
        return actions, to_download

    # -- main -------------------------------------------------------------
    def run(self) -> RunSummary:
        self.log("client: {} ({})".format(self.config.name, self.config.description))
        self.log("gate: {}:{}".format(self.config.gate_host, self.config.gate_port))
        versions, cdn_list = fetch_versions(self.config)
        azl = versions.get(config.VERSION_AZL)
        if azl is None:
            raise PipelineError("gate server did not report an {} version".format(config.VERSION_AZL))
        self.summary.assets_version = azl.version
        self.log("assets version: {}".format(azl.version))

        cdn_urls = normalize_cdn_urls(self.config.cdn_url, cdn_list)
        self.log("cdn: {}".format(", ".join(cdn_urls)))

        stored = self._load_stored_version()
        reuse_hash_file = (
            not self.options.force
            and stored.get("raw") == azl.raw
            and self.hash_file.is_file()
        )

        with HttpDownloader(cdn_urls) as downloader:
            if reuse_hash_file:
                self.log("hash list: unchanged, reusing cache")
                hashes_text = self.hash_file.read_text(encoding="utf-8")
            else:
                self.log("hash list: downloading {}".format(azl.url_path))
                hashes_text = downloader.get_text(azl.url_path)
            try:
                hashes = parse_hash_list(hashes_text)
            except ValueError as exc:
                raise PipelineError("invalid hash list: {}".format(exc))
            self.log("  {} entries".format(len(hashes)))

            res_entries = self._select_res_entries(hashes)
            self.log("spine resource bundles: {}".format(len(res_entries)))

            name_entries = [
                hashes[path] for path in (config.TABLE_SKIN, config.TABLE_SHIP) if path in hashes
            ]
            name_missing = [entry for entry in name_entries if self._cached_bundle(entry) is None]

            if self.options.dry_run and name_missing:
                # without the name tables cached there is no way to tell which
                # bundles are real skins, so report the worst case
                pending = name_missing + [
                    entry for entry in res_entries if self._cached_bundle(entry) is None
                ]
                self.log(
                    "cache: {} file(s) to download ({})".format(
                        len(pending), human_bytes(sum(e.size for e in pending))
                    )
                )
                return self.summary

            if name_missing:
                self._download_all(downloader, name_missing)
            if not self.options.dry_run:
                self._save_state(azl, hashes_text)

            catalog = self._build_catalog(hashes)
            organizer = Organizer(Path(self.options.output_dir), self._manifest_path())
            organizer.load_manifest()
            actions, to_download = self._plan(res_entries, catalog, organizer, azl.version)

            self.log(
                "cache: {} bundle(s) to download ({})".format(
                    len(to_download), human_bytes(sum(e.size for e in to_download))
                )
            )
            if self.options.dry_run:
                for entry in to_download[:20]:
                    self.log("  would download {} ({})".format(entry.path, human_bytes(entry.size)))
                return self.summary
            self._download_all(downloader, to_download)

        if self.summary.failures:
            self.log("  {} download(s) failed".format(len(self.summary.failures)))

        current_skins = set()
        for planned in actions:
            current_skins.add(planned.skin_key)
            if planned.kind == "reuse":
                existing = organizer.entries[planned.skin_key]
                existing.ship_name = planned.entry.ship_name
                existing.skin_name = planned.entry.skin_name
                existing.bundle_md5 = planned.entry.bundle_md5
                organizer.entries[planned.skin_key] = existing
                self.summary.reused_skins += 1
                continue
            if planned.kind == "adopt":
                organizer.entries[planned.skin_key] = planned.entry
                self.summary.adopted_skins += 1
                continue

            bundle_path = self._cached_bundle(planned.bundle)
            if bundle_path is None:
                # keep the old skin untouched when its new bundle is unavailable
                self.summary.failures.append((planned.bundle.path, "missing from cache"))
                continue
            existing = organizer.entries.get(planned.skin_key)
            if existing is not None and existing.ship_key != planned.entry.ship_key:
                organizer.remove_skin(planned.skin_key)
            try:
                spines = unpack_spine_bundle(bundle_path)
            except Exception as exc:  # noqa: BLE001 - report and continue with other skins
                self.summary.failures.append((planned.bundle.path, "unpack failed: {}".format(exc)))
                continue
            try:
                organizer.write_skin(planned.entry, spines)
            except OSError as exc:
                # keep the previous files when the disk write fails
                self.summary.failures.append(
                    (planned.bundle.path, "write failed: {}".format(exc))
                )
                continue
            self.summary.updated_skins += 1
            if self.summary.updated_skins % 10 == 0:
                self.log("  unpacked {} skins".format(self.summary.updated_skins))

        for skin_key in list(organizer.entries):
            if skin_key not in current_skins:
                if organizer.remove_skin(skin_key):
                    self.summary.removed_skins += 1

        organizer.save_manifest(self.config.name, azl.version)
        if self.summary.adopted_skins:
            self.log(
                "note: no cached manifest, adopted {} existing skin(s) as-is; "
                "run with --force to re-check them against the server".format(
                    self.summary.adopted_skins
                )
            )
        index_path = organizer.write_index()
        self.log(
            "index: {} ({} ships, {} skins)".format(
                index_path, len(organizer.build_index()), len(organizer.entries)
            )
        )
        self._check_output(organizer)

        if not self.options.keep_cache:
            self._prune_cache(hashes)

        return self.summary

    def _check_output(self, organizer: Organizer) -> None:
        """Fail the run if any skin is missing files referenced by the index."""
        missing: List[str] = []
        for entry in organizer.entries.values():
            directory = organizer.skin_dir(entry)
            if not entry.spines:
                missing.append("{}: no spines".format(entry.skin_key))
                continue
            for spine in entry.spines:
                names = [spine.get("skelName"), spine.get("atlasName")]
                names.extend(spine.get("pages") or [])
                for name in names:
                    path = directory / str(name or "")
                    if not name or not path.is_file() or path.stat().st_size == 0:
                        missing.append(str(path))
        if missing:
            self.log("completeness: {} file(s) missing".format(len(missing)))
            for path in missing[:10]:
                self.log("  missing {}".format(path))
            self.summary.failures.append(("output", "{} missing file(s)".format(len(missing))))
        else:
            self.log("completeness: {} skins verified".format(len(organizer.entries)))

    def _prune_cache(self, hashes: Dict[str, HashEntry]) -> None:
        keep = {entry.md5 for entry in hashes.values()}
        if not self.bundle_dir.is_dir():
            return
        removed = 0
        for path in self.bundle_dir.iterdir():
            if path.is_file() and path.name not in keep:
                path.unlink()
                removed += 1
        if removed:
            self.log("cache: pruned {} file(s)".format(removed))
