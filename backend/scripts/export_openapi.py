"""Write the API's OpenAPI schema as JSON (RP-22).

The web app generates its TypeScript types from this file (openapi-typescript). Needs no
database, Redis or `.env`: the schema is built without starting the app.

Usage (from backend/):  uv run python scripts/export_openapi.py [OUTPUT]   (default: stdout)
"""

import argparse
import json
import sys
from pathlib import Path

from app.main import app


def schema_json() -> str:
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", nargs="?", type=Path, help="file to write (default: stdout)")
    args = parser.parse_args(argv)
    if args.output is None:
        sys.stdout.write(schema_json())
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(schema_json())


if __name__ == "__main__":
    main()
