"""Extract Spine skeletons, atlases and textures from ``spinepainting/*_res`` bundles."""

import io
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import UnityPy

# AzurLane bundles advertise a placeholder Unity version ("5.x.x") while their
# content was built with a modern editor; UnityPy needs the real one to pick
# the correct type trees.
UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.51f1"

warnings.filterwarnings("ignore", message="No valid Unity version found.*")

_ATLAS_PAGE = re.compile(r"^([^\s:][^:]*\.(?:png|jpg|jpeg|webp))\s*$", re.IGNORECASE)


@dataclass
class SpinePage:
    name: str
    data: bytes


@dataclass
class SpineAsset:
    skel_name: str
    skel_data: bytes
    atlas_name: str
    atlas_text: str
    pages: List[SpinePage] = field(default_factory=list)


class UnpackError(RuntimeError):
    pass


def parse_atlas_pages(atlas_text: str) -> List[str]:
    """Return the page file names declared by a Spine atlas."""
    pages: List[str] = []
    for line in atlas_text.splitlines():
        if not line or line[0].isspace():
            continue
        match = _ATLAS_PAGE.match(line.rstrip())
        if not match:
            continue
        name = match.group(1).strip()
        if name not in pages:
            pages.append(name)
    return pages


def _text_bytes(value: Union[str, bytes]) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8", "surrogateescape")
    return bytes(value)


def unpack_spine_bundle(path: Union[str, Path]) -> List[SpineAsset]:
    """Unpack one resource bundle into a list of :class:`SpineAsset`."""
    env = UnityPy.load(str(path))

    text_assets: Dict[str, bytes] = {}
    textures: Dict[str, object] = {}
    for obj in env.objects:
        kind = obj.type.name
        if kind == "TextAsset":
            data = obj.read()
            name = getattr(data, "m_Name", "") or ""
            text_assets[name] = _text_bytes(data.m_Script)
        elif kind == "Texture2D":
            data = obj.read()
            name = getattr(data, "m_Name", "") or ""
            textures[name] = data

    atlases = {
        name[: -len(".atlas")]: (name, raw)
        for name, raw in text_assets.items()
        if name.lower().endswith(".atlas")
    }
    if not atlases:
        raise UnpackError("no atlas found in {}".format(path))

    skeletons: List[SpineAsset] = []
    for base, (atlas_name, atlas_raw) in sorted(atlases.items()):
        found = _find_skeleton(text_assets, base)
        if found is None:
            raise UnpackError("no skeleton for {} in {}".format(base, path))
        skel_name, skel_data, is_json = found
        atlas_text = atlas_raw.decode("utf-8", "replace")
        asset = SpineAsset(
            skel_name=base + (".json" if is_json else ".skel"),
            skel_data=skel_data,
            atlas_name=atlas_name,
            atlas_text=atlas_text,
        )
        for page_name in parse_atlas_pages(atlas_text):
            texture = _find_texture(textures, page_name)
            if texture is None:
                raise UnpackError(
                    "missing texture {!r} for {} in {}".format(page_name, base, path)
                )
            asset.pages.append(SpinePage(name=_page_filename(page_name), data=_texture_png(texture)))
        if not asset.pages:
            raise UnpackError("no atlas pages for {} in {}".format(base, path))
        skeletons.append(asset)

    if not skeletons:
        raise UnpackError("no skeleton found in {}".format(path))
    return skeletons


def _find_skeleton(
    text_assets: Dict[str, bytes], base: str
) -> Optional[Tuple[str, bytes, bool]]:
    """Find the skeleton text asset belonging to an atlas ``base``.

    Skeletons are stored either as ``<base>.skel`` (binary) or as ``<base>`` /
    ``<base>.json`` (JSON).  Returns ``(name, data, is_json)``.
    """
    candidates = [base + ".skel", base + ".json", base]
    for candidate in candidates:
        for name, raw in text_assets.items():
            if name.lower().endswith(".atlas"):
                continue
            if name.casefold() != candidate.casefold():
                continue
            is_json = name.lower().endswith(".json") or raw.lstrip()[:1] == b"{"
            return name, raw, is_json
    return None


def _page_filename(page_name: str) -> str:
    name = Path(page_name.replace("\\", "/")).name
    stem = re.sub(r"\.(png|jpg|jpeg|webp)$", "", name, flags=re.IGNORECASE)
    return stem + ".png"


def _find_texture(textures: Dict[str, object], page_name: str) -> Optional[object]:
    stem = re.sub(
        r"\.(png|jpg|jpeg|webp)$", "", Path(page_name.replace("\\", "/")).name, flags=re.IGNORECASE
    )
    if stem in textures:
        return textures[stem]
    for name, data in textures.items():
        if name.casefold() == stem.casefold():
            return data
    return None


def _texture_png(texture: object) -> bytes:
    image = texture.image  # type: ignore[attr-defined]
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


def read_spine_dir(directory: Union[str, Path]) -> List[Dict[str, object]]:
    """Read spine metadata from an already unpacked skin directory.

    Used to adopt an existing ``docs/`` tree (for example after the cache was
    deleted) without downloading the resource bundle again.  Returns the same
    ``{"skelName", "atlasName", "pages"}`` records that go into ``index.json``,
    or an empty list when the directory is missing or incomplete.
    """
    directory = Path(directory)
    if not directory.is_dir():
        return []
    files = {path.name: path for path in directory.iterdir() if path.is_file()}
    by_lower = {name.casefold(): name for name in files}

    spines: List[Dict[str, object]] = []
    atlases = sorted(
        (name[: -len(".atlas")], name)
        for name in files
        if name.lower().endswith(".atlas")
    )
    for base, atlas_name in atlases:
        skel_name = None
        for candidate in (base + ".skel", base + ".json"):
            found = by_lower.get(candidate.casefold())
            if found:
                skel_name = found
                break
        if skel_name is None:
            # one incomplete spine means the whole directory must be rebuilt,
            # otherwise partial output would be adopted as if it were complete
            return []

        atlas_text = files[atlas_name].read_text(encoding="utf-8", errors="replace")
        pages: List[str] = []
        for page_name in parse_atlas_pages(atlas_text):
            filename = _page_filename(page_name)
            if filename not in files:
                return []
            pages.append(filename)
        if not pages:
            return []
        spines.append({"skelName": skel_name, "atlasName": atlas_name, "pages": pages})
    return spines
