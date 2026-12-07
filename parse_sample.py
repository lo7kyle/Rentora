"""Phase 1 CLI Utility: Parse a local raw listing text file into validated JSON.

Usage:
    python parse_sample.py path/to/listing.txt
    python parse_sample.py --text "Dog-friendly, $300 deposit. 3 bed / 2 bath. $3,900/mo in North San Jose."
"""

import argparse
import json
from pathlib import Path
import sys

from app.schemas import RawListingInput
from app.services.parser import parse_listing
from app.services.scorer import ScoredRentalListing


def main() -> int:
    parser = argparse.ArgumentParser(description="Parse and score a raw rental listing.")
    parser.add_argument("file", nargs="?", help="Path to a text file containing raw listing copy")
    parser.add_argument("--text", help="Inline raw listing text")
    parser.add_argument("--url", default="https://example.com/sample-listing", help="Listing source URL")
    parser.add_argument("--platform", default="Zillow", help="Source platform name")
    args = parser.parse_args()

    if args.text:
        raw_text = args.text
    elif args.file:
        raw_text = Path(args.file).read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        raw_text = sys.stdin.read()
    else:
        parser.error("Provide a file path, --text, or pipe text via stdin.")
        return 2

    raw_input = RawListingInput(
        source_url=args.url,
        source_platform=args.platform,
        raw_text=raw_text,
        ingest_channel="cli",
    )
    parsed, mode = parse_listing(raw_input)
    scored = ScoredRentalListing(parsed, raw_text=raw_text)

    output = {
        "parser_mode": mode,
        "parsed": parsed.model_dump(),
        "scoring": scored.to_score_result().model_dump(),
    }
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
