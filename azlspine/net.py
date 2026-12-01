"""Game server version query, CDN hash list and file downloads."""

import hashlib
import os
import socket
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from .config import ClientConfig, VERSION_AZL


class NetworkError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# hash list (``path,size,md5`` CSV published by the CDN)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class HashEntry:
    path: str
    size: int
    md5: str

    @property
    def resource_path(self) -> str:
        return "resource/" + self.md5


def parse_hash_list(text: str) -> Dict[str, HashEntry]:
    entries: Dict[str, HashEntry] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        path, size, md5 = line.split(",")
        entries[path] = HashEntry(path=path, size=int(size), md5=md5)
    return entries


# --------------------------------------------------------------------------
# gate server version query (protobuf over a small custom frame)
#   request  = 7 byte header + payload, command 10800, state=21, platform="0"
#   response = command 10801 with a list of "$type$version$hash" strings
# --------------------------------------------------------------------------
GATE_COMMAND_VERSION = 10800
ADV_HEADER_LEN = 7
HEADER_NOID_LEN = ADV_HEADER_LEN - 2


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise NetworkError("truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _parse_protobuf(buf: bytes) -> Dict[int, List[Tuple[int, object]]]:
    fields: Dict[int, List[Tuple[int, object]]] = {}
    pos = 0
    while pos < len(buf):
        key, pos = _read_varint(buf, pos)
        field_number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, pos = _read_varint(buf, pos)
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            value = buf[pos:pos + length]
            pos += length
        elif wire_type == 5:
            value = buf[pos:pos + 4]
            pos += 4
        elif wire_type == 1:
            value = buf[pos:pos + 8]
            pos += 8
        else:
            raise NetworkError("unsupported protobuf wire type {}".format(wire_type))
        fields.setdefault(field_number, []).append((wire_type, value))
    return fields


def _encode_version_request(state: int = 21, platform: bytes = b"0") -> bytes:
    payload = b"\x08" + bytes([state]) + b"\x12" + bytes([len(platform)]) + platform
    total = (len(payload) or 1) + HEADER_NOID_LEN
    header = (
        total.to_bytes(2, "big")
        + b"\x00"
        + GATE_COMMAND_VERSION.to_bytes(2, "big")
        + (0).to_bytes(2, "big")
    )
    return header + payload


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise NetworkError("connection closed by gate server")
        data += chunk
    return data


@dataclass(frozen=True)
class VersionInfo:
    type_name: str
    version: str
    raw: str

    @property
    def url_path(self) -> str:
        return "hash/" + self.raw


def parse_version_string(raw: str) -> VersionInfo:
    parts = raw.split("$")[1:]
    if not parts:
        raise NetworkError("malformed version string {!r}".format(raw))
    type_name = parts[0]
    if type_name == VERSION_AZL and len(parts) >= 3:
        version = ".".join(parts[1:-1])
    elif len(parts) >= 3:
        version = parts[1]
    else:
        version = ""
    return VersionInfo(type_name=type_name, version=version, raw=raw)


def fetch_versions(
    config: ClientConfig, timeout: float = 20.0
) -> Tuple[Dict[str, VersionInfo], List[str]]:
    try:
        sock = socket.create_connection((config.gate_host, config.gate_port), timeout=timeout)
    except OSError as exc:
        raise NetworkError(
            "cannot reach gate server {}:{}: {}".format(config.gate_host, config.gate_port, exc)
        )
    try:
        sock.sendall(_encode_version_request())
        header = _recv_exact(sock, ADV_HEADER_LEN)
        if header[2] != 0:
            raise NetworkError("unexpected gate response header")
        payload_size = int.from_bytes(header[0:2], "big") - HEADER_NOID_LEN
        command_id = int.from_bytes(header[3:5], "big")
        if command_id != GATE_COMMAND_VERSION + 1:
            raise NetworkError("unexpected gate response command {}".format(command_id))
        payload = _recv_exact(sock, payload_size)
    except OSError as exc:
        raise NetworkError("gate server connection failed: {}".format(exc))
    finally:
        sock.close()

    fields = _parse_protobuf(payload)
    versions: Dict[str, VersionInfo] = {}
    for wire_type, value in fields.get(4, []):
        if wire_type != 2:
            continue
        raw = value.decode("utf-8", "replace")
        if raw.startswith("$"):
            info = parse_version_string(raw)
            versions[info.type_name] = info
    cdn_list = [
        value.decode("utf-8", "replace").rstrip("/")
        for wire_type, value in fields.get(10, [])
        if wire_type == 2
    ]
    return versions, cdn_list


def normalize_cdn_urls(primary: str, extra: Iterable[str]) -> List[str]:
    urls: List[str] = []
    for url in [primary] + list(extra):
        if not url:
            continue
        url = url.rstrip("/")
        if url not in urls:
            urls.append(url)
    return urls


# --------------------------------------------------------------------------
# HTTP downloader
# --------------------------------------------------------------------------
class HttpDownloader:
    """Small retrying downloader working against a list of CDN hosts."""

    def __init__(
        self,
        cdn_urls: List[str],
        timeout: float = 30.0,
        retries: int = 3,
        user_agent: str = "azlspine/1.0",
    ) -> None:
        self.cdn_urls = cdn_urls
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        # compare raw bytes against the hash list; never let requests decompress
        self.session.headers.update({"User-Agent": user_agent, "Accept-Encoding": "identity"})

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "HttpDownloader":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _urls(self, path: str) -> Iterable[str]:
        for base in self.cdn_urls:
            yield "{}/android/{}".format(base, path.lstrip("/"))

    def get_text(self, path: str) -> str:
        last_error: Optional[Exception] = None
        for _attempt in range(self.retries):
            for url in self._urls(path):
                try:
                    response = self.session.get(url, timeout=self.timeout)
                    if response.status_code == 200:
                        return response.text
                    last_error = NetworkError("HTTP {} for {}".format(response.status_code, url))
                except requests.RequestException as exc:
                    last_error = exc
            time.sleep(1.0)
        raise NetworkError("failed to download {}: {}".format(path, last_error))

    def download(
        self,
        path: str,
        destination: os.PathLike,
        expected_size: Optional[int] = None,
        expected_md5: Optional[str] = None,
    ) -> None:
        destination = os.fspath(destination)
        last_error: Optional[Exception] = None
        for _attempt in range(self.retries):
            for url in self._urls(path):
                tmp_path = destination + ".part"
                try:
                    with self.session.get(url, timeout=self.timeout, stream=True) as response:
                        if response.status_code != 200:
                            last_error = NetworkError(
                                "HTTP {} for {}".format(response.status_code, url)
                            )
                            continue
                        digest = hashlib.md5()
                        written = 0
                        with open(tmp_path, "wb") as handle:
                            for chunk in response.iter_content(chunk_size=262144):
                                if not chunk:
                                    continue
                                handle.write(chunk)
                                digest.update(chunk)
                                written += len(chunk)
                    if expected_size is not None and written != expected_size:
                        raise NetworkError(
                            "size mismatch for {}: got {} expected {}".format(
                                path, written, expected_size
                            )
                        )
                    if expected_md5 is not None and digest.hexdigest() != expected_md5:
                        raise NetworkError(
                            "md5 mismatch for {}: got {} expected {}".format(
                                path, digest.hexdigest(), expected_md5
                            )
                        )
                    os.replace(tmp_path, destination)
                    return
                except (requests.RequestException, NetworkError, OSError) as exc:
                    last_error = exc
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
            time.sleep(1.0)
        raise NetworkError("failed to download {}: {}".format(path, last_error))
