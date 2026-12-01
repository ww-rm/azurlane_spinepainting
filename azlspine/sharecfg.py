"""Reader for AzurLane ``sharecfgdata`` tables.

The tables are *not* Unity assets and are not encrypted either: each file is a
sequence of records, where a record starts with a fake LuaJIT bytecode header
and is followed by a flat ``(key, value)`` stream using a small tagged
serialization:

    record   : ULEB(record length) | 3 container bytes | ULEB(upvalues)
               | ULEB(knum) | ULEB(kgc) | ULEB(instruction count)
               | 4 * instruction count | 2 * upvalues
               | ULEB * knum
    tags     : 0x00 nil, 0x02/0x03 integer, 0x04 double,
               0x01 0x00 n 0x00 array of n-1 values, 0x01 n 0x00 dict of n pairs,
               anything else is a string
    string   : ULEB(byte length + 5) followed by bytes masked with ``0xFF - i``

Field names can be located inside a record by searching for the encoded name,
which is what the table layout allows without reimplementing LuaVM semantics.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

TableValue = Optional[Union[int, str]]


class ShareCfgError(ValueError):
    pass


def _unmask(segment: bytes) -> bytes:
    return bytes(byte ^ ((0xFF - index) & 0xFF) for index, byte in enumerate(segment))


class _Reader:
    def __init__(self, buf: bytes, pos: int = 0, end: Optional[int] = None) -> None:
        self.buf = buf
        self.pos = pos
        self.end = len(buf) if end is None else end

    def take(self, size: int) -> bytes:
        if self.pos + size > self.end:
            raise ShareCfgError("unexpected end of record")
        value = self.buf[self.pos:self.pos + size]
        self.pos += size
        return value

    def uleb(self, max_bytes: int = 10) -> int:
        result = 0
        shift = 0
        for _ in range(max_bytes):
            if self.pos >= self.end:
                raise ShareCfgError("unexpected end of record in uleb")
            byte = self.buf[self.pos]
            self.pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
        raise ShareCfgError("uleb too long")


def _read_string(reader: _Reader) -> str:
    length = reader.uleb(2) - 5
    if length < 0:
        raise ShareCfgError("negative string length")
    if length == 0:
        return ""
    return _unmask(reader.take(length)).decode("utf-8", "replace")


def _read_value(reader: _Reader) -> Optional[Union[int, str]]:
    """Read a scalar value; nested tables are never needed by this tool."""
    if reader.pos >= reader.end:
        raise ShareCfgError("value truncated")
    tag = reader.buf[reader.pos]
    if tag == 0x00:
        reader.pos += 1
        return None
    if tag in (0x02, 0x03):
        reader.pos += 1
        value = reader.uleb()
        return value - (1 << 32) if value & (1 << 31) else value
    if tag == 0x01:
        return None  # table or boolean marker, not used here
    return _read_string(reader)


def _read_header(reader: _Reader) -> Tuple[int, int]:
    start = reader.pos
    record_length = reader.uleb()
    length_size = reader.pos - start
    reader.take(3)  # frame size / frame size with flags / flags
    upvalues = reader.uleb(1)
    knum = reader.uleb()
    reader.uleb()  # kgc
    instructions = reader.uleb()
    reader.take(4 * instructions)
    reader.take(2 * upvalues)
    for _ in range(knum):
        reader.uleb()
    return record_length, length_size


def iter_record_bounds(buf: bytes) -> Iterator[Tuple[int, int]]:
    """Yield ``(start, end)`` byte bounds of every record in ``buf``."""
    pos = 0
    size = len(buf)
    while pos < size:
        reader = _Reader(buf, pos)
        try:
            record_length, length_size = _read_header(reader)
        except ShareCfgError:
            return
        total = length_size + record_length
        if total <= 0 or pos + total > size:
            return
        yield pos, pos + total
        pos += total


def encode_key(key: str) -> bytes:
    """Answer the on-disk representation of a field name."""
    raw = key.encode("utf-8")
    length = len(raw) + 5
    prefix = bytearray()
    while length >= 0x80:
        prefix.append((length & 0x7F) | 0x80)
        length >>= 7
    prefix.append(length)
    return bytes(prefix) + bytes(
        byte ^ ((0xFF - index) & 0xFF) for index, byte in enumerate(raw)
    )


def read_field(buf: bytes, start: int, end: int, key: str) -> TableValue:
    """Return the value of ``key`` inside one record, or ``None`` if absent."""
    marker = encode_key(key)
    offset = buf.find(marker, start, end)
    if offset < 0:
        return None
    try:
        return _read_value(_Reader(buf, offset + len(marker), end))
    except ShareCfgError:
        return None


@dataclass
class ShareCfgTable:
    """One ``sharecfgdata`` table loaded from disk."""

    path: Path
    data: bytes

    @classmethod
    def load(cls, path: Union[str, Path]) -> "ShareCfgTable":
        path = Path(path)
        return cls(path=path, data=path.read_bytes())

    def record_bounds(self) -> List[Tuple[int, int]]:
        return list(iter_record_bounds(self.data))

    def rows(self, keys: Sequence[str]) -> List[Dict[str, TableValue]]:
        """Extract ``keys`` (plus ``id``) from every record."""
        wanted = ["id"] + [k for k in keys if k != "id"]
        return [
            {key: read_field(self.data, start, end, key) for key in wanted}
            for start, end in self.record_bounds()
        ]


# --------------------------------------------------------------------------
# ship / skin name resolution built on top of the tables above
# --------------------------------------------------------------------------
PLACEHOLDER = re.compile(r"\{namecode:(\d+)\}")
PURE_PLACEHOLDER = re.compile(r"^\{namecode:(\d+)\}$")
# Names such as "{namecode:197}(μ兵装)" or "{namecode:6}.改": a placeholder plus
# a short variant marker.
PLACEHOLDER_PREFIX = re.compile(r"^\{namecode:\d+\}(?P<suffix>[^，,。！!？?；;：:、\s]{0,10})$")
# "改" marks retrofit skins; the resource name uses a "_g" marker for them.
RETROFIT_SUFFIX = ".改"
# Trailing resource-name markers: _2 / _g (retrofit) / _hx (harmonised) / ...
_TRAILING_MARKER = re.compile(r"_(?:\d+|g|hx|super|doa|asmr|cv)$", re.IGNORECASE)


@dataclass(frozen=True)
class SkinInfo:
    name: str
    prefab: str
    painting: str
    ship_group: int
    group_index: int


@dataclass(frozen=True)
class ShipInfo:
    name: str


def _as_skin(row: Dict[str, TableValue]) -> Optional[SkinInfo]:
    try:
        skin_id = int(row["id"])  # type: ignore[arg-type]
        prefab = str(row.get("prefab") or "")
        painting = str(row.get("painting") or prefab)
        ship_group = int(row.get("ship_group") or 0)  # type: ignore[arg-type]
        group_index = int(row.get("group_index") or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if skin_id < 0 or not prefab:
        return None
    return SkinInfo(
        name=str(row.get("name") or "").strip(),
        prefab=prefab,
        painting=painting,
        ship_group=ship_group,
        group_index=group_index,
    )


class NameCatalog:
    """Ship/skin name database built from ``sharecfgdata`` tables."""

    def __init__(
        self,
        skin_rows: Iterable[Dict[str, TableValue]],
        ship_rows: Iterable[Dict[str, TableValue]],
    ) -> None:
        self.skins: List[SkinInfo] = [s for s in (_as_skin(r) for r in skin_rows) if s]
        self.ships: Dict[int, ShipInfo] = {}

        for row in ship_rows:
            try:
                ship_id = int(row["id"])  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            group = ship_id // 10
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            # id = group * 10 + index (1..4); the first row of a group wins.
            self.ships.setdefault(group, ShipInfo(name=name))

        self._default_prefab: Dict[int, str] = {}
        for skin in self.skins:
            if skin.group_index == 0 and skin.ship_group:
                self._default_prefab.setdefault(skin.ship_group, skin.prefab)

        # Some skin names are pure "{namecode:NN}" placeholders (mostly the
        # default skin of a ship).  Those codes can be bound to a ship group,
        # which lets us expand placeholders without any client-side table.
        self._learned_codes: Dict[str, str] = {}
        for skin in self.skins:
            match = PURE_PLACEHOLDER.match(skin.name or "")
            if not match or not skin.ship_group:
                continue
            ship = self.ships.get(skin.ship_group)
            if ship:
                self._learned_codes.setdefault(match.group(1), ship.name)

        self._by_painting: Dict[str, SkinInfo] = {}
        self._by_prefab: Dict[str, SkinInfo] = {}
        for skin in self.skins:
            self._by_painting.setdefault(skin.painting.casefold(), skin)
            self._by_prefab.setdefault(skin.prefab.casefold(), skin)

    # -- lookup -----------------------------------------------------------
    def match_skin(self, asset_base: str) -> Optional[SkinInfo]:
        """Find the skin that owns a ``spinepainting/<asset_base>_res`` bundle."""
        key = asset_base.casefold()
        return self._by_painting.get(key) or self._by_prefab.get(key)

    def ship_of(self, skin: SkinInfo) -> Optional[ShipInfo]:
        return self.ships.get(skin.ship_group)

    def ship_key(self, skin: SkinInfo) -> str:
        prefab = self._default_prefab.get(skin.ship_group)
        if not prefab:
            prefab = _TRAILING_MARKER.sub("", skin.prefab)
        return prefab.casefold()

    def ship_name(self, skin: SkinInfo) -> str:
        ship = self.ship_of(skin)
        return ship.name if ship else ""

    # -- naming -----------------------------------------------------------
    def expand(self, text: str) -> str:
        if not text or "{namecode:" not in text:
            return text

        def replace(match: "re.Match[str]") -> str:
            code = match.group(1)
            return self._learned_codes.get(code) or match.group(0)

        return PLACEHOLDER.sub(replace, text)

    def skin_name(self, skin: SkinInfo) -> str:
        raw = (skin.name or "").strip()
        ship_name = self.ship_name(skin)
        expanded = self.expand(raw).strip()

        if expanded and not PLACEHOLDER.search(expanded):
            name = expanded
        else:
            name = self._fallback_name(raw, ship_name)

        if skin.prefab.casefold().endswith("_g") and name and not name.endswith("改"):
            name += RETROFIT_SUFFIX
        return name

    def _fallback_name(self, raw: str, ship_name: str) -> str:
        if not ship_name:
            return raw
        match = PLACEHOLDER_PREFIX.match(raw)
        if match:
            # "{namecode:197}(μ兵装)" -> "博伊西(μ兵装)"
            return (ship_name + match.group("suffix")).strip()
        if raw and PLACEHOLDER.search(raw):
            # "小{namecode:480}" -> "小埃吉尔"; only accept when the ship's own
            # name ends up in the result, so placeholders that point at some
            # other entity are rejected.
            candidate = PLACEHOLDER.sub(ship_name, raw).strip()
            if candidate and ship_name in candidate:
                return candidate
        return ship_name
