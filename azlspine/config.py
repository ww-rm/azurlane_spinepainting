"""Static configuration: game clients, CDN hosts and default paths."""

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "docs"
DEFAULT_CACHE_DIR = PROJECT_ROOT / ".cache" / "azlspine"

# Asset version types published by the gate server. Only the ones this tool
# needs are listed here; the server may return more.
#   hashname is the name used in the version string, e.g. $azhash$9$7$456$6f5a...
#   The main list ("AZL") contains every asset bundle, including spinepainting/*.
VERSION_AZL = "azhash"


@dataclass(frozen=True)
class ClientConfig:
    """Connection parameters for one game client."""

    name: str
    gate_host: str
    gate_port: int
    cdn_url: str
    description: str = ""


# Gate servers answer the version request (command 10800) on the given port;
# the response also carries a list of alternative CDN hosts.
CLIENTS: Dict[str, ClientConfig] = {
    "CN": ClientConfig(
        "CN",
        "line1-login-bili-blhx.bilibiligame.net",
        80,
        "https://line3-patch-blhx.bilibiligame.net",
        "国服 (bilibili)",
    ),
    "EN": ClientConfig(
        "EN",
        "blhxusgate.yo-star.com",
        80,
        "https://blhxusstatic.yo-star.com",
        "美服 (YoStar)",
    ),
    "JP": ClientConfig(
        "JP",
        "blhxjploginapi.azurlane.jp",
        80,
        "https://blhxstatic.yo-star.com",
        "日服 (YoStar)",
    ),
    "KR": ClientConfig(
        "KR",
        "bl-kr-gate.xdg.com",
        80,
        "http://blcdn.imtxwy.com",
        "韩服",
    ),
    "TW": ClientConfig(
        "TW",
        "prod-all-login.azurlane.tw",
        10080,
        "http://blhxstatic.azurlane.tw",
        "台服",
    ),
}

DEFAULT_CLIENT = "CN"

# Bundle path prefix that holds the spine dynamic paintings.
SPINE_PREFIX = "spinepainting/"
# Resource bundles hold the skeleton/atlas/textures for one painting.
RES_SUFFIX = "_res"

# sharecfgdata tables needed to resolve Chinese names.
TABLE_SKIN = "sharecfgdata/ship_skin_template"
TABLE_SHIP = "sharecfgdata/ship_data_statistics"


def client_config(name: str) -> ClientConfig:
    try:
        return CLIENTS[name.upper()]
    except KeyError:
        raise KeyError(
            "unknown client {!r}, expected one of: {}".format(name, ", ".join(CLIENTS))
        )


def client_names() -> List[str]:
    return list(CLIENTS)
