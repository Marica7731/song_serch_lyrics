from __future__ import annotations

import re

from app.songfind.prompt_rules import FEATURED_ARTIST_FORMAT_RULE, JAPANESE_LYRIC_SEARCH_RULE

JP_CHAR_RE = re.compile(r"[ぁ-んァ-ン一-龯ー]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
FOREIGN_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ]{4,}|[\u0400-\u04FF]{2,}")


def _model_label(model: dict) -> str:
    return f"{model.get('engine','')}.{model.get('model_size','')}".strip(".") or "model"


def filter_models_by_label(model_items: list[dict], labels: set[str] | None = None) -> list[dict]:
    if not labels:
        return list(model_items)
    kept = []
    for item in model_items:
        label = f"{item.get('engine', '')}.{item.get('model_size', '')}".strip(".")
        if label in labels:
            kept.append(item)
    return kept


def build_search_segments_from_models(model_items: list[dict], max_segments: int = 5) -> list[str]:
    phrase_scores: dict[str, float] = {}
    for item in model_items:
        text = sanitize_search_text(item.get("text", ""))
        if not text:
            continue
        for phrase in _extract_candidate_phrases(text):
            phrase_scores[phrase] = max(phrase_scores.get(phrase, 0.0), _phrase_score(phrase))
    ranked = sorted(phrase_scores.items(), key=lambda item: (item[1], len(item[0])), reverse=True)
    return [phrase for phrase, _ in ranked[: max_segments or 1]]


def build_transcription_quality_warnings(model_items: list[dict]) -> list[str]:
    warnings = []
    seen = set()
    for item in model_items:
        label = _model_label(item)
        raw_text = str(item.get("text") or "")
        reason = _quality_warning_reason(raw_text)
        if not reason:
            continue
        line = f"- [{label}] {reason}"
        if line not in seen:
            seen.add(line)
            warnings.append(line)
    return warnings


def sanitize_search_text(text: str) -> str:
    clean = re.sub(r"<\|[^|]+?\|>", " ", text or "")
    clean = re.sub(r"\[[^\]]+?\]", " ", clean)
    clean = re.sub(r"[【】◆◇■□※♪★☆]", " ", clean)
    clean = re.sub(r"(あ|い|う|え|お|ー)\1{2,}", r"\1\1", clean)
    clean = re.sub(r"(Sound Hodori|사운드 호돌이|サウンド ホドリ|Instagram)", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"(作詞・作曲・編曲|作詞・編曲・編曲|音楽)\s*", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _quality_warning_reason(text: str) -> str:
    stripped = re.sub(r"\s+", "", text or "")
    if not stripped:
        return ""
    jp_chars = len(JP_CHAR_RE.findall(stripped))
    latin_chars = len(LATIN_CHAR_RE.findall(stripped))
    foreign_words = len(FOREIGN_WORD_RE.findall(text or ""))
    cyrillic_chars = len(CYRILLIC_RE.findall(stripped))
    unique_chars = len(set(stripped))
    most_common_ratio = _most_common_char_ratio(stripped)
    if len(stripped) >= 24 and (unique_chars <= 3 or most_common_ratio >= 0.72):
        return "转写疑似崩坏：单字/短音重复过多，不要把这段当作有效歌词搜索。"
    if jp_chars >= 30 and (foreign_words >= 5 or cyrillic_chars >= 2):
        return "转写疑似污染：日文段落混入多段外语/异文字，优先重跑或只把稳定日文短句当弱线索。"
    if _repeated_clause_count(text) >= 4:
        return "转写疑似循环：同一长句重复出现，优先重跑，不要把重复段当作完整歌词。"
    if latin_chars >= 80 and latin_chars > max(40, jp_chars * 2):
        return "日语任务里英文占比异常：可能是 ASR 把日文唱段误译/幻觉成英文，只能当弱线索。"
    return ""


def _most_common_char_ratio(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    return max(counts.values()) / len(text)


def _repeated_clause_count(text: str) -> int:
    clauses = [
        re.sub(r"\s+", "", clause)
        for clause in re.split(r"[。！？!?…\n]+", text or "")
        if len(re.sub(r"\s+", "", clause)) >= 10
    ]
    counts: dict[str, int] = {}
    for clause in clauses:
        counts[clause] = counts.get(clause, 0) + 1
    return max(counts.values(), default=0)


def _extract_candidate_phrases(text: str) -> list[str]:
    clauses = [
        clause.strip()
        for clause in re.split(r"[。！？…\n]", text)
        if clause.strip()
    ]
    phrases: list[str] = []
    for idx, clause in enumerate(clauses):
        short_clause = clause[:48].strip()
        if _is_good_phrase(short_clause):
            phrases.append(short_clause)
        if idx + 1 < len(clauses):
            pair = f"{clauses[idx][:24].strip()} {clauses[idx + 1][:24].strip()}".strip()
            if _is_good_phrase(pair):
                phrases.append(pair[:64])
    return phrases


def _is_good_phrase(text: str) -> bool:
    stripped = text.replace(" ", "")
    if len(stripped) < 8:
        return False
    if len(set(stripped)) <= 3 or _most_common_char_ratio(stripped) >= 0.65:
        return False
    jp_chars = len(JP_CHAR_RE.findall(stripped))
    latin_chars = len(LATIN_CHAR_RE.findall(stripped))
    if jp_chars < max(6, len(stripped) // 2):
        return False
    if latin_chars > jp_chars:
        return False
    return True


def _phrase_score(text: str) -> float:
    stripped = text.replace(" ", "")
    unique_chars = len(set(stripped))
    jp_chars = len(JP_CHAR_RE.findall(stripped))
    score = min(len(stripped), 32) * 0.8
    score += min(unique_chars, 16) * 0.6
    score += jp_chars * 0.5
    if "君" in stripped or "僕" in stripped:
        score += 3.0
    if "好き" in stripped or "会い" in stripped:
        score += 3.0
    return score


def _fence_text(text: str) -> str:
    return (text or "").replace("```", "'''").strip()


def _format_codex_result_rule(
    *,
    output_with_filename: bool,
    start_index: int,
    end_index: int,
    index_width: int,
    numbered_output: bool,
) -> list[str]:
    start_example = f"{start_index:0{index_width}d}"
    if output_with_filename:
        return [
            "输出一个 `text` 代码块，按输入顺序逐行写 `文件名 | 歌名 - 歌手`。",
            "证据不足时写 `文件名 | 未确定 - 未确定`。",
            "不要写链接、来源、查询记录、证据表、解释或 Markdown 表格。",
        ]
    if not numbered_output:
        return [
            "输出一个 `text` 代码块，按输入顺序逐行写 `歌名 - 歌手`。",
            "不要写编号和文件名；证据不足时写 `未确定 - 未确定`。",
            "不要写链接、来源、查询记录、证据表、解释或 Markdown 表格。",
        ]
    return [
        f"输出一个 `text` 代码块，编号范围只能是 `{start_index:0{index_width}d}` 到 `{end_index:0{index_width}d}`。",
        f"每行格式必须是 `{start_example}. 歌名 - 歌手`；证据不足时写 `{start_example}. 未确定 - 未确定`。",
        f"编号至少 {index_width} 位补零，不能少号、跳号、重排或重新从 01 开始。",
        "不要写文件名、链接、来源、查询记录、证据表、解释或 Markdown 表格。",
    ]


def build_codex_prompt(
    batch_items: list[dict],
    output_with_filename: bool = False,
    start_index: int = 1,
    part_number: int = 1,
    total_parts: int = 1,
    numbered_output: bool = True,
) -> str:
    end_index = start_index + max(len(batch_items) - 1, 0)
    index_width = max(2, len(str(end_index)))
    range_label = f"{start_index:0{index_width}d}-{end_index:0{index_width}d}" if batch_items else "empty"
    lines: list[str] = [
        f"# Codex 搜歌任务 第 {part_number}/{total_parts} 组",
        "",
        "## 任务目标",
        f"- 本组范围：{range_label}",
        f"- 输入条目数：{len(batch_items)}",
        "- 自行联网确认每个条目的最可能歌曲，优先用 ASR 连续歌词独立搜索，再核对官方标准曲名（含前导符号、用字、大小写）与歌手；评论候选仅作低权重辅助线索，不得跳过歌词核实。",
        "- 不把直播主、翻唱页、歌词转载页或频道名当作原唱；VOCALOID/UTAU/CeVIO 优先写原曲作者和原始音源。",
        "- 遇到质量警告、英文占比异常、单字重复或证据不足时，输出未确定，不要硬猜。",
        "",
        "## 输出要求",
    ]
    for rule in _format_codex_result_rule(
        output_with_filename=output_with_filename,
        start_index=start_index,
        end_index=end_index,
        index_width=index_width,
        numbered_output=numbered_output,
    ):
        lines.append(f"- {rule}")
    lines.extend(
        [
            "- 官方标题里的数字、小数、符号、括号要保留；非官方翻译、注音、引用编号和网页来源要删除。",
            "- 动画、电影、游戏、角色/声优或版本信息只能作为识别线索，普通主结果里不要追加作品来源或版本说明。",
            "",
            "## 快速策略",
            "- 直接阅读转写文本，优先选择连续歌词或语言变体独立搜索；评论候选仅作低权重辅助线索，不得直接照抄。",
            "- 同一直播歌单可参考前后曲风和候选，但最终每条都要独立验证。",
            "- 返回前自检行数必须等于本组条目数。",
            "- 只输出规定的歌单代码块，不附来源、链接、查询记录或 Verification 表。",
            "",
            "## 条目",
            "",
        ]
    )

    for offset, item in enumerate(batch_items):
        item_number = start_index + offset
        item_label = f"{item_number:0{index_width}d}"
        file_name = item.get("file_name", "")
        lines.extend([f"### {item_label}. {file_name}", ""])
        warning_lines = build_transcription_quality_warnings(item.get("models", []))
        visual = item.get("visual_evidence")
        visual_lines: list[str] = []
        if isinstance(visual, dict):
            ocr_values = visual.get("ocr_texts", [])
            ocr_errors = visual.get("ocr_errors", [])
            ocr_texts = (
                [str(value).strip() for value in ocr_values if str(value).strip()]
                if isinstance(ocr_values, list)
                else []
            )
            visual_error_count = len(ocr_errors) if isinstance(ocr_errors, list) else 0
            if ocr_texts:
                visual_lines = [
                    "画面文字识别候选（辅助证据，不能单独证明演唱者）：",
                    *[f"- {value}" for value in ocr_texts],
                    "- 画面中的作词、作曲、制作或字幕署名不一定是演唱者；需独立核实。",
                ]
                if visual_error_count:
                    visual_lines.append(f"- 另有 {visual_error_count} 张画面处理失败，其余可用候选仍需核实。")
            elif visual.get("status") == "complete_no_ocr_text":
                visual_lines = [
                    "画面文字识别：已处理抽样画面，但没有提取到可读文字；不要据此推断没有曲名画面。",
                ]
            else:
                visual_lines = [
                    f"画面证据不可用，处理状态为 {str(visual.get('status') or 'unknown')}；不要据此推断没有曲名画面。",
                ]
        lines.append("**质量提示**")
        if warning_lines:
            lines.extend(warning_lines)
        else:
            lines.append("- 无明显质量警告")
        lines.extend(["", "**转写文本**", ""])
        transcript_lines = []
        for model in item.get("models", []):
            text = sanitize_search_text((model.get("text") or "").strip())
            if not text:
                continue
            transcript_lines.append(f"[{_model_label(model)}] {text[:900]}")
        if transcript_lines:
            lines.extend(["```text", _fence_text("\n".join(transcript_lines)), "```"])
        else:
            lines.append("- 无有效转写")
        if visual_lines:
            lines.extend(["", "**画面文字辅助证据**", "", *visual_lines])
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_web_prompt(
    batch_items: list[dict],
    output_with_filename: bool = False,
    start_index: int = 1,
    part_number: int = 1,
    total_parts: int = 1,
    numbered_output: bool = True,
) -> str:
    blocks = []
    for item in batch_items:
        transcript_lines = []
        for model in item.get("models", []):
            label = _model_label(model)
            text = sanitize_search_text((model.get("text") or "").strip())
            if not text:
                continue
            transcript_lines.append(f"[{label}] {text[:900]}")
        warning_lines = build_transcription_quality_warnings(item.get("models", []))
        visual = item.get("visual_evidence")
        ocr_values = visual.get("ocr_texts", []) if isinstance(visual, dict) else []
        ocr_errors = visual.get("ocr_errors", []) if isinstance(visual, dict) else []
        visual_texts = (
            [str(value).strip() for value in ocr_values if str(value).strip()]
            if isinstance(ocr_values, list)
            else []
        )
        visual_error_count = len(ocr_errors) if isinstance(ocr_errors, list) else 0
        visual_section = ""
        if isinstance(visual, dict):
            if visual_texts:
                visual_body = (
                    "画面文字识别候选（辅助证据，不能单独证明演唱者）：\n"
                    + "\n".join(f"- {value}" for value in visual_texts)
                    + "\n- 画面中的作词、作曲、制作或字幕署名不一定是演唱者；需独立核实。"
                )
                if visual_error_count:
                    visual_body += f"\n- 另有 {visual_error_count} 张画面处理失败，其余可用候选仍需核实。"
            elif visual.get("status") == "complete_no_ocr_text":
                visual_body = "画面文字识别：已处理抽样画面，但没有提取到可读文字；不要据此推断没有曲名画面。"
            else:
                visual_body = (
                    f"画面证据不可用，处理状态为 {str(visual.get('status') or 'unknown')}；"
                    "不要据此推断没有曲名画面。"
                )
            visual_section = "\n\n" + visual_body
        blocks.append(
            f"文件: {item.get('file_name','')}\n"
            f"转写质量提示:\n" + ("\n".join(warning_lines) if warning_lines else "- 无明显质量警告") + "\n\n"
            f"转写文本:\n" + ("\n".join(transcript_lines) if transcript_lines else "- 无有效转写")
            + visual_section
        )

    end_index = start_index + max(len(batch_items) - 1, 0)
    index_width = max(2, len(str(end_index)))
    start_example = f"{start_index:0{index_width}d}"

    if output_with_filename:
        output_rule = (
            "3. 最终先输出一个 `text` 代码块，按输入顺序逐行输出，格式必须是 `文件名 | 歌名 - 歌手`；普通主结果不要追加作品来源、角色/声优、版本名义或说明尾注。\n"
            "4. 如果证据不足，输出 `文件名 | 未确定 - 未确定`。\n"
            "5. 数字、小数或符号开头的官方歌名必须原样保留，例如 `8.32 - *Luna`；不能把歌名里的 `8.32` 当作编号、序号、时间或噪声删除。\n"
            "6. 主结果代码块禁止输出链接、引用标记、网页来源名、证据说明、非官方括号补充、解释、额外说明、Markdown 表格。\n"
            "7. 只输出这一个主结果 `text` 代码块；不要另建任何清单、附加文件或附加代码块。\n"
            "8. 除主结果代码块外，不要输出任何解释或补充文字。\n\n"
        )
    elif not numbered_output:
        output_rule = (
            "3. 最终先输出主结果 `text` 代码块，按输入文件顺序逐行输出，格式必须是 `歌名 - 歌手`；普通主结果不要追加作品来源、角色/声优、版本名义或说明尾注。\n"
            "4. 主结果代码块里不要输出编号，不要输出文件名。\n"
            "5. 如果证据不足，对应行输出 `未确定 - 未确定`。\n"
            "6. 主结果代码块禁止输出链接、引用标记、网页来源名、证据说明、非官方括号补充、解释、额外说明、Markdown 表格。\n"
            "7. 主结果代码块只能包含与文件数量一致的结果行，例如 3 个文件就只能输出 3 行。\n"
            "8. 主结果代码块每一行只允许出现：歌名、空格、连字符、空格、歌手。\n"
            "9. 数字、小数或符号开头的官方歌名必须原样保留，例如 `8.32 - *Luna` 是合法输出；不能把歌名里的 `8.32` 当作编号、时间戳或无效字符。\n"
            "10. 在输出前先自检：主结果代码块里如果含有 `文件:`、`来源`、`http`、`|`、行首编号，或尾部作品/角色/版本说明，就从主结果代码块删除这些内容后再输出；方括号只有在属于官方歌名或官方歌手名本体时才允许保留，禁止保留 `[1]`、`[歌ネット]`、`[Wikipedia]`、`[TVアニメ XXX]`、`[映画 XXX]`、`[ゲーム XXX]`、`[作品名]`、`[角色名、声优名]` 这类引用、网页名或来源说明；圆括号只有在属于官方歌名或官方歌手名时才允许保留。\n"
            "11. 只输出这一个主结果 `text` 代码块，不要另建任何清单或附加文件；代码块最后一条结果后保留一个空行。\n\n"
        )
    else:
        output_rule = (
            f"3. 最终先输出主结果 `text` 代码块，按输入文件顺序逐行输出，格式必须是 `{start_example}. 歌名 - 歌手`；普通主结果不要追加作品来源、角色/声优、版本名义或说明尾注。\n"
            "4. 主结果代码块里不要输出文件名。\n"
            f"5. 如果证据不足，对应行输出 `{start_example}. 未确定 - 未确定` 这种格式。\n"
            "6. 主结果代码块禁止输出链接、引用标记、网页来源名、证据说明、非官方括号补充、解释、额外说明、Markdown 表格。\n"
            "7. 主结果代码块只能包含与文件数量一致的编号行，例如 7 个文件就只能输出 7 行。\n"
            f"8. 编号必须始终使用至少 {index_width} 位补零，必须像 `01`、`02` 这样，不允许写成 `1.`。\n"
            f"9. 本组编号范围只能是 `{start_index:0{index_width}d}` 到 `{end_index:0{index_width}d}`，不能少、不能多、不能跳号。\n"
            "10. 主结果代码块每一行只允许出现：补零后的编号、句点、空格、歌名、空格、连字符、空格、歌手。\n"
            "11. 数字、小数或符号开头的官方歌名必须原样保留，例如 `10. 8.32 - *Luna` 是合法输出；不能把歌名里的 `8.32` 当作编号、序号、时间或噪声删除。\n"
            "12. 在输出前先自检：主结果代码块里如果含有 `文件:`、`来源`、`http`、`|`，或尾部作品/角色/版本说明，就从主结果代码块删除这些内容后再输出；方括号只有在属于官方歌名或官方歌手名本体时才允许保留，禁止保留 `[1]`、`[歌ネット]`、`[Wikipedia]`、`[TVアニメ XXX]`、`[映画 XXX]`、`[游戏 XXX]`、`[作品名]`、`[角色名、声优名]` 这类引用、网页名或来源说明；圆括号只有在属于官方歌名或官方歌手名时才允许保留。\n"
            "13. 只输出这一个主结果 `text` 代码块，不要另建任何清单或附加文件；代码块最后一条结果后保留一个空行。\n\n"
        )

    if output_with_filename:
        numbering_rule = (
            "这是一批按文件名定位的任务。\n"
            "忽略你在本会话里之前输出过的任何编号、歌名列表、候选结论和格式习惯。\n"
            "按输入文件顺序判断，不要自行增删文件。\n"
        )
    elif not numbered_output:
        numbering_rule = (
            "这是一批拖入的单曲文件识别任务。\n"
            "忽略你在本会话里之前输出过的任何编号、歌名列表、候选结论和格式习惯。\n"
            "按输入文件顺序判断，但最终主结果不要输出编号，也不要输出文件名。\n"
        )
    elif start_index <= 1:
        numbering_rule = (
            "这是一批全新的独立任务，不是前面任务的续写。\n"
            "忽略你在本会话里之前输出过的任何编号、歌名列表、候选结论和格式习惯。\n"
            f"无论上文出现过什么序号，这一批都必须从 {start_index:0{index_width}d} 开始重新编号。\n"
        )
    else:
        numbering_rule = (
            f"这是同一批任务拆分后的第 {part_number}/{total_parts} 组。\n"
            f"前面第 1 到 {start_index - 1} 首已经在上一轮输出过，这一组只负责第 {start_index} 到 {end_index} 首。\n"
            f"不要重复前面已经输出过的歌曲，也不要把本组重新从 01 编号。\n"
            f"这一次必须从 {start_index:0{index_width}d} 开始连续编号，到 {end_index:0{index_width}d} 结束。\n"
        )

    return (
        "你现在要帮我根据下面这些歌曲转写结果识别歌名。请你自己联网搜索，不要依赖我提供的搜索结果。\n"
        + numbering_rule
        + "要求：\n"
        "1. 每个文件单独判断最可能的歌曲。\n"
        "2. 优先根据日文歌词的连续两句或一句半去搜索，必要时多次搜索。\n"
        "2.1 视觉复核由独立车道从原始视频按已知时间范围取帧，不使用渲染切片或自动语音识别音频切片；联网搜歌不等待视觉复核。若上下文已经提供截图或画面文字，可作为曲名线索，但不要向用户索要截图。\n"
        "2.1.1 自动提取的画面文字只是候选证据；标题卡可提示曲名，但作词、作曲、制作或字幕署名不一定是演唱者，需另外核实。\n"
        "2.2 如果是术力口/VOCALOID/ボカロ曲，优先找到原创曲信息，不要把翻唱或 cover 当作原唱；歌手栏必须写成 `P主或作者 feat.原始音源歌姬/声库`，例如 `ひとしずくP feat.鏡音リン・鏡音レン`。只写 P 主或作者、未写音源时不得定稿。\n"
        "2.3 只有真正的客演、音源歌姬或声库才使用 `feat.`；普通组合、双人组、多人歌手或联合艺人不要硬写 `feat.`，可用 `、`、`/`、`&` 或官方写法连接。\n"
        "2.4 如果某条写着“转写疑似崩坏”或转写只有单字重复，禁止根据这段硬猜；应结合完整转写、评论候选或前后歌单检索，仍不足就输出未确定。\n"
        "2.5 如果某条写着“英文占比异常”，说明 ASR 可能把日文唱段误译成英文；英文只能作为弱线索，必须通过日文歌词、官方曲名或可信页面交叉验证后再确定。\n"
        "2.5.1 可使用歌词站、音乐平台、视频投稿、曲目数据库、歌切档案或其他具有合理置信度的网页核对；不要求官网或固定来源数量，也不要在结果中附链接。\n"
        f"2.5.2 {JAPANESE_LYRIC_SEARCH_RULE}\n"
        "2.6 数字、小数、符号开头的标题也可能是真实歌名，必须按官方写法保留，例如 `8.32 - *Luna`；不要把 `8.32` 误当成编号、时间戳或无效字符。\n"
        "2.7 歌名或歌手的官方括号属于名称主体时必须保留；注音、罗马字、英文对照、翻译、演唱说明这类非官方补充要删除。\n"
        "2.8 如果歌名或歌手明显写错、大小写不规范、艺名不标准，必须改成官方/原曲标准写法；用户或转写文本里的写法不一定可靠。\n"
        "2.8.1 日本个人歌手、声优、演员、艺人如果有常用日文艺名、汉字名或假名名义，歌手栏优先使用日文标准写法，不要使用罗马字或全大写英文转写；例如 `MIKA NAKASHIMA`、`NANA starring MIKA NAKASHIMA` 统一规范为 `中島美嘉`，不追加电影/角色/企划来源。\n"
        "2.8.1.1 日文原曲必须使用日本官方发行页的原标题，禁止采用评论 `[en]` 翻译段、罗马音标题或海外商店 localized title；例如必须写 `祝福`、`青のすみか`，不能写 `The Blessing`、`Where Our Blue Is`。官方原标题本来就是拉丁字母（如 `IRIS OUT`）时原样保留；只有切片能证明是独立发行的 English Version 才采用英文版标题。\n"
        "2.8.2 日本/中国/韩国等 CJK 艺名、汉字名、假名名义内部不要插入空格，例如必须写 `秦基博`、`大塚愛`、`澤田空海理`，禁止写成 `秦 基博`、`大塚 愛`、`澤田 空海理`。\n"
        "2.8.3 如果歌手或团体的官方主名本来就是拉丁字母艺名或英文团体名，例如 `Aimer`、`LiSA`、`YOASOBI`、`RADWIMPS`、`Vaundy`、`ONE OK ROCK`，按官方大小写和英文单词空格保留，不要强行翻成日文。\n"
        "2.8.4 RADWIMPS 的 `前前前世` 和 `スパークル` 很容易混淆，不能只凭歌手或《君の名は。》来源判断；必须用歌词关键词核对：`前前前世` 常见线索是 `前前前世から僕は`，`スパークル` 常见线索是 `まだこの世界は僕を飼いならしてたいみたいだ`、`美しくもがくよ`、`互いの砂時計`。\n"
        "2.8.5 易混曲必须二次判定：凡是同一歌手、同一作品、同一系列、同一动画/电影、同一歌枠高频曲之间可能混淆的条目，必须先从 ASR 中抽取 2 到 4 句较独特的连续歌词片段逐项命中；如果 ASR 命中的歌词明显属于 A 曲，而评论候选、模型直觉或常见歌单倾向 B 曲，以歌词命中为准。只有歌手、作品、曲风或标题候选对得上，但歌词没有命中时，不能定稿，必须写未确定。\n"
        "2.8.6 输出前逐项自检 ASR 歌词、独立检索网页结果与评论线索是否存在明显冲突，并逐首核对曲名用字、大小写、前导符号（如 `#`）及歌手写法（含 P主尾缀）；评论区主观且可能误认或写错字，不得直接照抄评论区或打包多首查询的摘要定稿。有合理且无冲突的候选即可定稿，不要因为没有官方链接而写未确定。\n"
        "2.8.7 "
        + FEATURED_ARTIST_FORMAT_RULE
        + "\n"
        "2.9 原创主、原唱、原曲作者优先；不要把翻唱者、直播主或 cover 页面当作歌手，除非证据表明那就是原始发表名义。\n"
        "2.10 术力口/VOCALOID/UTAU/CeVIO 等歌曲必须写成 `P主或作者 feat.原始音源歌姬/声库`；如果是多个音源，用 `・` 连接，例如 `鏡音リン・鏡音レン`，不要用逗号或斜杠。缺少可核验音源时输出未确定。\n"
        "2.11 虚拟偶像、企划曲、团体名按官方名写，例如 `hololive IDOL PROJECT`、`星街すいせい`、`AZKi`、`ReGLOSS`；不要自行缩写或改成频道名。\n"
        "2.12 如果动画、电影、游戏、企划或角色歌来源能帮助确认歌曲，只把它当识别线索；普通主结果不要在歌手后追加 `[TVアニメ XXX]`、`[映画 XXX]`、`[ゲーム XXX]`、`[作品名]`、`[角色名、声优名]` 或版本来源尾注。\n"
        "2.12.1 例外：遇到 `僕のヒーローアカデミア`、`我的英雄学院`、`ヒロアカ` 或 `My Hero Academia` 相关歌曲时，不要追加任何作品来源尾注，即使来源明确也只输出 `歌名 - 歌手`，例如 `空に歌えば - amazarashi`。\n"
        "2.13 角色歌/声优歌要先区分基础歌名、官方歌手名义和来源说明：如果官方平台或歌词页把角色名、声优名、版本说明、剧中版本、话数或演唱角色放在歌名括号里，不要把这段留在歌名里；只有官方发行名义本身就是角色/声优名时才写进歌手字段，其他作品/角色/版本来源不进入普通主结果。\n"
        "2.13.1 只有当官方发行名义本身就是角色名/声优名/角色组合时，才把角色或声优写进歌手字段，例如 `歌名 - 角色名(CV:声优)`；如果官方发行名义是团体、企划或原曲作者，角色/声优/版本信息不进入普通主结果。\n"
        "2.14 后续对话规则：如果我补充某个未确定编号的 `歌名 - 歌手`，按标准写法规范化后采用；无需向我返回来源或链接。\n"
        "2.15 补充后必须重新输出本组完整歌单：保留之前已经确定的所有行，只替换或补上我修正的编号；禁止只回复单个补充项，禁止只输出“已确认”。仍然只用主结果 `text` 代码块输出完整编号范围。\n"
        + output_rule
        + "\n\n".join(blocks)
    )
