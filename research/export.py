"""Export durable research artifacts from Postgres without touching the live bot."""
import argparse
import os
from pathlib import Path

from research.postgres import ResearchStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("research/data/export"))
    parser.add_argument("--run-id")
    parser.add_argument("--print-report", action="store_true")
    args = parser.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("DATABASE_URL must reference the existing Railway Postgres")
    store = ResearchStore.open(url)
    try:
        run_id = store.export(args.out, args.run_id)
    finally:
        store.close()
    print(f"Exported research run {run_id} to {args.out}")
    if args.print_report:
        print((args.out / "REPORT.md").read_text())


if __name__ == "__main__":
    main()
