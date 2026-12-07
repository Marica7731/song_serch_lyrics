"""Recover archived ASR evidence by joining exact source ranges to settled songs."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from catalogue import normalized
from replay_archive import KANA

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.archive_timeline_songlists import SOURCE
from scripts.build_independent_asr_inventory import ASR_RE, ROW_RE, TIMELINE_RE
from scripts.validate_final_songlists import PENDING_MARKERS, RANGE_LINE_RE, TEXT_BLOCK_RE, UNRESOLVED_MARKERS


TRANSCRIPT = re.compile(r"^\[(?P<model>existing_srt\.[\w.-]+)\] (?P<text>[^\n]+)$", re.M)


def seconds(stamp):
    hour, minute, second = map(int, stamp.split(":"))
    return hour * 3600 + minute * 60 + second


def songlist_ranges(root):
    result = defaultdict(dict)
    for path in sorted(root.rglob("歌单_*.md")):
        text = path.read_text(encoding="utf-8-sig")
        if "待回传" in path.name:
            continue
        headers = list(SOURCE.finditer(text))
        for index, header in enumerate(headers):
            end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
            blocks = TEXT_BLOCK_RE.findall(text[header.end():end])
            if len(blocks) != 3:
                continue
            for line in blocks[2].splitlines():
                row = RANGE_LINE_RE.fullmatch(line.strip())
                if not row:
                    continue
                artist, title = row["artist"], row["title"]
                if any(marker in artist or marker in title for marker in UNRESOLVED_MARKERS + PENDING_MARKERS):
                    continue
                occurrence = header[2], seconds(row["start"]), seconds(row["end"])
                identity = normalized(title), normalized(artist)
                result[occurrence].setdefault(identity, (title, artist, path.relative_to(root).as_posix()))
    return result


def prompt_ranges(path):
    text = path.read_text(encoding="utf-8-sig")
    fragments = defaultdict(dict)
    for block in ASR_RE.finditer(text):
        body = block["body"].split("转写文本:", 1)
        if len(body) != 2:
            continue
        for evidence in TRANSCRIPT.finditer(body[1]):
            transcript = evidence["text"].strip()
            if KANA.search(transcript):
                digest = sha256(transcript.encode()).hexdigest()
                fragments[block["video"], block["slice"]][digest] = evidence["model"], transcript
    for timeline in TIMELINE_RE.finditer(text):
        video = timeline["video"]
        for row in ROW_RE.finditer(timeline["body"]):
            sources = fragments.get((video, row["slice"]))
            if sources:
                occurrence = video, seconds(row["start"]), seconds(row["end"])
                if occurrence[1] < occurrence[2]:
                    yield occurrence, row["slice"], sources


def recover(inventory, previous, prompts, songlists):
    small = next(group for group in inventory["libraries"] if group["library"] == "culua")
    catalogue = defaultdict(set)
    for row in small["items"]:
        catalogue[normalized(row["title"]), normalized(row["artist"])].add(row["id"])
    used = {(item["source"], item["start"], item["end"])
            for entry in previous["entries"] for item in entry["evidence"]}
    labels = songlist_ranges(songlists)
    gathered = defaultdict(dict)
    path_counts = Counter()
    for path in sorted(prompts.rglob("网页版GPT大搜歌提示词*.md")):
        path_counts["examined_prompt_files"] += 1
        relative = path.relative_to(prompts).as_posix()
        for occurrence, event, sources in prompt_ranges(path):
            for digest, (model, _) in sources.items():
                gathered[occurrence].setdefault(digest, (relative, event, model))
    counts = Counter()
    links = []
    for occurrence, sources in sorted(gathered.items()):
        if occurrence in used:
            counts["previous_srt_occurrence"] += 1
            continue
        identities = labels.get(occurrence, {})
        if len(identities) != 1:
            counts["missing_or_conflicting_final_range"] += 1
            continue
        if len(sources) != 1:
            counts["conflicting_asr_texts"] += 1
            continue
        identity, (title, artist, archive) = next(iter(identities.items()))
        works = catalogue.get(identity, ())
        if len(works) != 1:
            counts["missing_or_ambiguous_culua_identity"] += 1
            continue
        digest, (prompt, event, model) = next(iter(sources.items()))
        video, start, end = occurrence
        links.append({"workId": next(iter(works)), "title": title, "artist": artist, "songlist": archive,
                      "videoId": video, "start": start, "end": end, "prompt": prompt,
                      "event": event, "model": model, "transcriptSha256": digest})
        counts["added_occurrences"] += 1
    old_works = {entry["libraryId"] for entry in previous["entries"]}
    linked = {row["workId"] for row in links}
    return {"schema": 1, "previous_srt_works": len(old_works), "additional_works": len(linked - old_works),
            "total_works_with_archived_evidence": len(linked | old_works), "inventory_works": small["total"],
            "counts": path_counts | counts, "model_counts": Counter(row["model"] for row in links), "cases": links}


def load_published_cases(evidence, root):
    by_prompt = defaultdict(list)
    seen = set()
    for entry in evidence["cases"]:
        occurrence = entry["videoId"], entry["start"], entry["end"]
        if occurrence in seen:
            raise ValueError("published receipt reuses a source range")
        seen.add(occurrence)
        by_prompt[entry["prompt"]].append((occurrence, entry))
    cases = []
    root = root.resolve(strict=True)
    for prompt, entries in sorted(by_prompt.items()):
        path = (root / prompt).resolve(strict=True)
        if not path.is_relative_to(root) or path.suffix != ".md":
            raise ValueError("published receipt points outside the prompt archive")
        fragments = {(occurrence, event, digest): (model, text)
                     for occurrence, event, rows in prompt_ranges(path)
                     for digest, (model, text) in rows.items()}
        for occurrence, entry in entries:
            model, text = fragments.get((occurrence, entry["event"], entry["transcriptSha256"]), (None, None))
            if not text or model != entry["model"]:
                raise ValueError(f"published ASR text changed for {prompt}/{entry['event']}")
            video, start, end = occurrence
            cases.append({"id": f"{video}/{start}-{end}", "segments": text.split(), "expected": {
                "id": entry["workId"], "title": entry["title"], "artist": entry["artist"],
            }})
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("inventory", "previous", "prompts", "songlists", "output"):
        parser.add_argument(f"--{field}", type=Path, required=True)
    args = parser.parse_args()
    inventory, previous = (json.loads(path.read_bytes()) for path in (args.inventory, args.previous))
    if previous["inventory"] != args.inventory.name:
        raise ValueError("SRT evidence refers to a different inventory")
    result = recover(inventory, previous, args.prompts, args.songlists)
    if not result["cases"]:
        raise ValueError(f"no additional published ASR evidence: {result['counts']}")
    result["inventorySha256"] = sha256(args.inventory.read_bytes()).hexdigest()
    result["previousSha256"] = sha256(args.previous.read_bytes()).hexdigest()
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"complete": "published_asr_evidence", **{key: val for key, val in result.items() if key != "cases"}}))


if __name__ == "__main__":
    main()
