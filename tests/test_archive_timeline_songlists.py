from __future__ import annotations

import json

import pytest

from scripts.archive_timeline_songlists import (
    POST_ARCHIVE,
    confirmed_part_title,
    load_download,
    post_receipts,
    posted_imports,
    replace_posted_titles,
)


def test_posted_songlist_is_joined_to_original_import_and_fills_placeholder(tmp_path):
    source = 'abcdefghijk'
    session = 'aabbccdd-1234-4321-ffff-010203040506'
    imports = tmp_path / 'biliup_imports'
    imports.mkdir()
    imported = {'uid': 1, 'session_id': session, 'source_video_id': source,
                'status': 'completed', 'queue_readback_count': 1, 'expected_file_names': ['V1-0001.mp4']}
    receipt = {'uid': 1, 'sessionId': session, 'sourceVideoId': source,
               'aid': 55, 'bvid': 'BV1234567890',
               'parts': [{'title': '01. トワ - 澄花', 'cid': 4, 'originalFileName': 'V1-0001.mp4'}]}
    (imports / f'{source}.json').write_text(json.dumps(imported), encoding='utf-8')
    (tmp_path / 'biliup-test.log').write_text(
        f'2026-11-27 05:13:53 INFO {POST_ARCHIVE}{json.dumps(receipt)}\n', encoding='utf-8'
    )
    receipts = post_receipts(tmp_path, '20261127')
    sources = [{'video_id': source, 'import_expected_count': 1}]
    posted = posted_imports(tmp_path, sources, receipts)
    assert posted[source][1].local == receipt

    v3 = {'items': [{'video_id': source, 'part_titles': ['01. 未确定 - 未确定']}]}
    markdown = (
        f'# [2026-11-27][{source}] VTuber\n\n'
        '```text\n01. 未确定 - 未确定\n```\n'
        '```text\n0:01:00 01. 未确定 / 未确定\n```\n'
        '```text\n0:01:00 ~ 0:02:00 01. 未确定 / 未确定\n```\n'
        f'```json\n{json.dumps(v3)}\n```\n'
    )
    downloaded = load_download(tmp_path / 'songlist.md', markdown.encode('utf-8'))
    corrected = replace_posted_titles(downloaded, {source: ['01. トワ - 澄花']})
    assert corrected.items[source]['part_titles'] == ['01. トワ - 澄花']
    assert '0:01:00 ~ 0:02:00 01. トワ / 澄花' in corrected.sections[source][1]
    assert '未确定' not in corrected.body.decode('utf-8')
    assert downloaded.items[source]['part_titles'] == ['01. 未确定 - 未确定']

    (imports / f'{source}.json').write_text(json.dumps(imported | {'uid': 2}), encoding='utf-8')
    with pytest.raises(ValueError, match='账号'):
        posted_imports(tmp_path, sources, receipts)
    (imports / f'{source}.json').write_text(
        json.dumps(imported | {'expected_file_names': ['V1-0002.mp4']}), encoding='utf-8'
    )
    with pytest.raises(ValueError, match='文件顺序'):
        posted_imports(tmp_path, sources, receipts)


def test_confirmed_part_title_rejects_wrong_position_and_placeholder():
    with pytest.raises(ValueError):
        confirmed_part_title('02. トワ - 澄花', 1)
    with pytest.raises(ValueError):
        confirmed_part_title('01. 未确定 - 澄花', 1)
