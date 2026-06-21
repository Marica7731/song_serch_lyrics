from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate local batch_results.json")
    parser.add_argument("batch_results")
    args = parser.parse_args()
    data = json.loads(Path(args.batch_results).read_text(encoding="utf-8"))
    total = len(data)
    identified = sum(1 for item in data if item.get("final_result", {}).get("status") == "identified")
    lyrics_only = sum(1 for item in data if item.get("final_result", {}).get("status") == "lyrics_only")
    failed = total - identified - lyrics_only
    report = {
        "total": total,
        "identified": identified,
        "lyrics_only": lyrics_only,
        "failed": failed,
        "identified_rate": round(identified / total, 4) if total else 0.0,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
