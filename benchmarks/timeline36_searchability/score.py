#!/usr/bin/env python3
"""Timeline 36 歌曲可搜度/耗时简易排名器（仅 Python 标准库）。

评价模式：
  live  = 输入真实搜歌结果的正确曲名 rank（1、2、3、0），最可信。
  proxy = 不联网，仅用独立歌词锚点检查 ASR 有无有效片段；只能用于快速预筛。
"""
import argparse
import csv
import json
import re
import statistics
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIELDS = ["model", "clip_id", "seconds", "rank", "transcript_path"]


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(re.findall(r"[\u3040-\u30ff\u3400-\u9fff0-9a-z]+", text))


def anchor_proxy(asr, anchors):
    """返回离线歌词指纹代理分 0～1，不代表实际搜索排名。"""
    text = normalize(asr)
    if not text:
        return 0.0, []
    similarities = []
    for anchor in anchors:
        phrase = normalize(anchor)
        if not phrase:
            continue
        if phrase in text:
            similarity = 1.0
        else:
            # 连续共用字串占锚点长度的比例；不使用歌名/艺人/评论信息
            matcher = SequenceMatcher(None, phrase, text, autojunk=False)
            similarity = matcher.find_longest_match(0, len(phrase), 0, len(text)).size / len(phrase)
        similarities.append(round(similarity, 3))
    if not similarities:
        return 0.0, []
    best = max(similarities)
    # 仅为自动预筛的启发式阈值；不得称为搜索命中率。
    if best >= 0.85 and (len(similarities) == 1 or min(similarities) >= 0.60):
        return 1.0, similarities
    if best >= 0.70:
        return 0.5, similarities
    return 0.0, similarities


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cases", type=Path, default=ROOT / "cases.json")
    p.add_argument("--input", type=Path, default=ROOT / "results.csv")
    p.add_argument("--mode", choices=["live", "proxy"], default="live")
    p.add_argument("--quality-weight", type=float, default=0.8)
    p.add_argument("--time-weight", type=float, default=0.2)
    p.add_argument("--stage", type=int, choices=[1, 2], default=1,
                   help="1=仅最小四首；2=全部八首")
    p.add_argument("--init-template", action="store_true", help="生成空结果 CSV，不进行评分")
    p.add_argument("--models", default="MODEL_A,MODEL_B", help="生成模板时使用的模型名，逗号分隔")
    args = p.parse_args()
    if args.quality_weight < 0 or args.time_weight < 0 or abs(args.quality_weight + args.time_weight - 1) > 1e-7:
        p.error("--quality-weight 与 --time-weight 必须非负，且合计为 1")
    cases = {x["clip_id"]: x for x in json.loads(args.cases.read_text(encoding="utf-8")) if x["stage"] <= args.stage}
    if args.init_template:
        args.input.parent.mkdir(parents=True, exist_ok=True)
        with args.input.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            for model in filter(None, (x.strip() for x in args.models.split(","))):
                for clip in cases:
                    writer.writerow({"model": model, "clip_id": clip, "seconds": "", "rank": "", "transcript_path": ""})
        print(f"已生成 {args.input}（{len(cases)} 首；无测试结果）")
        return
    with args.input.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    selected = defaultdict(dict)
    for row in rows:
        model, clip = row["model"].strip(), row["clip_id"].strip()
        if clip not in cases:
            continue
        if not model or clip in selected[model]:
            raise ValueError(f"模型名为空或重复行: {model!r}, {clip}")
        try:
            seconds = float(row["seconds"])
        except (TypeError, ValueError):
            raise ValueError(f"{model}/{clip} 缺少 seconds") from None
        if seconds <= 0:
            raise ValueError(f"{model}/{clip} seconds 必须 >0")
        if args.mode == "live":
            try:
                rank = int(row["rank"])
            except (TypeError, ValueError):
                raise ValueError(f"{model}/{clip} 的 rank 必须是 0、1、2、3") from None
            if rank not in (0, 1, 2, 3):
                raise ValueError(f"{model}/{clip} rank 应是 0、1、2、3")
            quality = 1.0 if rank == 1 else 0.5 if rank in (2, 3) else 0.0
            detail = f"Top-{rank}" if rank else "Top3 未找到"
        else:
            transcript_path = row.get("transcript_path", "").strip()
            if not transcript_path:
                raise ValueError(f"{model}/{clip} 缺少 transcript_path")
            file_path = Path(transcript_path)
            if not file_path.is_absolute():
                file_path = args.input.resolve().parent / file_path
            if not file_path.is_file():
                raise FileNotFoundError(file_path)
            quality, sims = anchor_proxy(file_path.read_text(encoding="utf-8-sig"), cases[clip]["anchors"])
            rank = None
            detail = f"参考片段相似度={sims}；非真实搜歌"
        selected[model][clip] = {"q": quality, "seconds": seconds, "rank": rank, "detail": detail}
    if not selected:
        raise ValueError("结果文件中没有匹配的模型/切片")
    for model, results in selected.items():
        missing = set(cases) - set(results)
        if missing:
            raise ValueError(f"{model} 缺少样本: {', '.join(sorted(missing))}；不比较不完整记录")
    fastest = {clip: min(selected[model][clip]["seconds"] for model in selected) for clip in cases}
    scores = []
    for model, results in selected.items():
        q = statistics.mean(x["q"] for x in results.values())
        # 同一音频切片内对比时间，避免不同切片长度造成干扰
        speed = statistics.mean(fastest[clip] / results[clip]["seconds"] for clip in cases)
        total = 100 * (args.quality_weight * q + args.time_weight * speed)
        n1 = sum(x["rank"] == 1 for x in results.values()) if args.mode == "live" else None
        n3 = sum(x["rank"] in (1, 2, 3) for x in results.values()) if args.mode == "live" else None
        scores.append({"model": model, "total": total, "q": q, "speed": speed,
                       "top1": n1, "top3": n3, "time": sum(x["seconds"] for x in results.values())})
    scores.sort(key=lambda x: (-x["total"], -x["q"], x["time"], x["model"]))
    print(f"评测={args.mode}（{'真实搜索' if args.mode == 'live' else '离线代理，不等于搜歌成功率'}） | "
          f"歌曲数={len(cases)} | 可搜度权重={args.quality_weight:.0%} | 时间权重={args.time_weight:.0%}")
    print("名次  模型                    总分    可搜度    时间分    Top1  Top3   耗时总计(s)")
    for i, x in enumerate(scores, 1):
        n1 = "-" if x["top1"] is None else str(x["top1"])
        n3 = "-" if x["top3"] is None else str(x["top3"])
        print(f"{i:>3}  {x['model'][:22]:<22}  {x['total']:>6.2f}   {x['q']*100:>6.1f}   "
              f"{x['speed']*100:>6.1f}    {n1:>3}   {n3:>3}     {x['time']:>8.1f}")
    print("\n逐切片明细：")
    for model in [x["model"] for x in scores]:
        for clip, value in selected[model].items():
            print(f"{model} | {clip} | {value['detail']} | 质量={value['q']:.2f} | 时间={value['seconds']:.2f}s")


if __name__ == "__main__":
    main()
