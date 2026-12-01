#!/usr/bin/env python
"""AzurLane spine painting unpacker.

Run without arguments to fetch the latest version and update ``docs/``:

    python main.py
"""

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from azlspine import __version__, config
from azlspine.net import NetworkError
from azlspine.pipeline import Pipeline, PipelineError, PipelineOptions, human_bytes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download and unpack AzurLane spine paintings into docs/.",
    )
    parser.add_argument(
        "--client",
        default=config.DEFAULT_CLIENT,
        choices=config.client_names(),
        help="game server (default: CN)",
    )
    parser.add_argument(
        "--output",
        default=str(config.DEFAULT_OUTPUT_DIR),
        help="output directory (default: docs)",
    )
    parser.add_argument(
        "--cache",
        default=str(config.DEFAULT_CACHE_DIR),
        help="cache directory (default: .cache/azlspine)",
    )
    parser.add_argument("--jobs", type=int, default=8, help="parallel downloads (default: 8)")
    parser.add_argument("--force", action="store_true", help="ignore cache and re-download everything")
    parser.add_argument("--dry-run", action="store_true", help="only report what would be downloaded")
    parser.add_argument(
        "--no-keep-cache",
        action="store_true",
        help="delete cached bundles that are no longer referenced",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    options = PipelineOptions(
        client=args.client,
        output_dir=Path(args.output),
        cache_dir=Path(args.cache),
        jobs=args.jobs,
        force=args.force,
        dry_run=args.dry_run,
        keep_cache=not args.no_keep_cache,
    )

    try:
        summary = Pipeline(options).run()
    except (NetworkError, PipelineError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130

    if args.dry_run:
        return 0

    print()
    print("client:          {}".format(summary.client))
    print("assets version:  {}".format(summary.assets_version))
    print(
        "downloaded:      {} file(s), {}".format(
            summary.downloaded_files, human_bytes(summary.downloaded_bytes)
        )
    )
    print("skins updated:   {}".format(summary.updated_skins))
    print("skins adopted:   {}".format(summary.adopted_skins))
    print("skins unchanged: {}".format(summary.reused_skins))
    print("skins removed:   {}".format(summary.removed_skins))
    if summary.unmatched:
        print("unmatched bundles: {} (non-ship paintings)".format(len(summary.unmatched)))
    if summary.failures:
        print("failures:        {}".format(len(summary.failures)))
        for path, error in summary.failures[:10]:
            print("  - {}: {}".format(path, error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
