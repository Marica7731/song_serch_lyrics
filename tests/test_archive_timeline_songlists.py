from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts.archive_timeline_songlists import (
    POST_ARCHIVE,
    PostReceipt,
    archive_from_posts,
    confirmed_part_title,
    load_download,
    post_receipts,
    posted_part_titles,
    posted_imports,
    replace_posted_titles,
    user_excluded_events,
    validate,
)


def test_user_exclusion_requires_original_import_identity(tmp_path):
    source = {'video_id': 'abcdefghijk', 'import_expected_count': 3, 'event_numbers': [2, 4, 8]}
    name = r'E:\clip\a\V1-0002_[abcdefghijk] song.mp4'
    imports = tmp_path / 'biliup_imports'
    imports.mkdir()
    (imports / 'abcdefghijk.json').write_text(json.dumps({'files': ['first', name, 'third']}), encoding='utf-8')
    exclusion = tmp_path / 'user_clip_exclusions.json'
    exclusion.write_text(json.dumps([{'file': name, 'state': 'deleted', 'reason': 'user_requested_delete'}]), encoding='utf-8')
    assert user_excluded_events(tmp_path, source) == {4}
    exclusion.write_text(json.dumps([{'file': name, 'state': 'requested', 'reason': 'user_requested_delete'}]), encoding='utf-8')
    assert user_excluded_events(tmp_path, source) == set()
    exclusion.write_text(json.dumps([{'file': name + 'x', 'state': 'deleted', 'reason': 'user_requested_delete'}]), encoding='utf-8')
    with pytest.raises(ValueError, match='原导入回执'):
        user_excluded_events(tmp_path, source)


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


def test_latest_successful_edit_uses_original_import_identity_and_cids(tmp_path):
    source = 'abcdefghijk'
    original_session = 'aabbccdd-1234-4321-ffff-010203040506'
    edit_session = 'aabbccdd-1234-4321-ffff-010203040507'
    imports = tmp_path / 'biliup_imports'
    imports.mkdir()
    imported = {'uid': 1, 'session_id': original_session, 'source_video_id': source,
                'status': 'completed', 'queue_readback_count': 1, 'expected_file_names': ['V1-0001.mp4']}
    (imports / f'{source}.json').write_text(json.dumps(imported), encoding='utf-8')
    original_part = {'title': '01. 未确定 - 未确定', 'cid': 4, 'originalFileName': 'V1-0001.mp4'}
    original = {'uid': 1, 'sessionId': original_session, 'sourceVideoId': source,
                'aid': 55, 'bvid': 'BV1234567890', 'parts': [original_part]}
    edited_part = original_part | {'title': '01. トワ - 澄花', 'originalFileName': ''}
    edited = original | {'sessionId': edit_session, 'parts': [edited_part]}
    # File rotation order does not determine which submission succeeded last.
    (tmp_path / 'biliup-a.log').write_text(
        f'2026-11-27 05:15:53 INFO {POST_ARCHIVE}{json.dumps(edited)}\n', encoding='utf-8'
    )
    (tmp_path / 'biliup-z.log').write_text(
        f'2026-11-27 05:13:53 INFO {POST_ARCHIVE}{json.dumps(original)}\n', encoding='utf-8'
    )
    sources = [{'video_id': source, 'import_expected_count': 1}]
    posted = posted_imports(tmp_path, sources, post_receipts(tmp_path, '20261127'))
    assert posted_part_titles(tmp_path, source, posted[source][1]) == [edited_part['title']]

    split = edited | {'parts': [edited_part, edited_part | {'cid': 5}]}
    (tmp_path / 'biliup-a.log').write_text(
        f'2026-11-27 05:15:53 INFO {POST_ARCHIVE}{json.dumps(split)}\n', encoding='utf-8'
    )
    with pytest.raises(ValueError, match='改切后的 ALE/EDL'):
        posted_imports(tmp_path, sources, post_receipts(tmp_path, '20261127'))


def test_confirmed_part_title_rejects_wrong_position_and_placeholder():
    with pytest.raises(ValueError):
        confirmed_part_title('02. トワ - 澄花', 1)
    with pytest.raises(ValueError):
        confirmed_part_title('01. 未确定 - 澄花', 1)


def test_verified_numbering_edit_keeps_original_cids_and_song_text(tmp_path):
    bvid, source = 'BV1234567890', 'abcdefghijk'
    parts = [{'title': '16. トワ - 澄花', 'cid': 4}, {'title': '17. 春 - テスト', 'cid': 9}]
    post = PostReceipt(2, bvid, 55, {'parts': parts})
    path = tmp_path / f'biliup_part_numbering_{bvid}.json'
    correction = {'status': 'verified', 'bvid': bvid, 'aid': 55, 'sourceVideoId': source,
                  'oldTitles': [part['title'] for part in parts], 'verifiedPartCount': 2,
                  'cids': [4, 9], 'newTitles': ['01. トワ - 澄花', '02. 春 - テスト']}
    path.write_text(json.dumps(correction), encoding='utf-8')
    assert posted_part_titles(tmp_path, source, post) == correction['newTitles']
    path.write_text(json.dumps(correction | {'cids': [9, 4]}), encoding='utf-8')
    with pytest.raises(ValueError, match='对齐'):
        posted_part_titles(tmp_path, source, post)


def test_complete_local_post_can_be_archived_without_a_download(tmp_path, monkeypatch):
    source = 'abcdefghijk'
    times = [SimpleNamespace(index=1, src_in='0:01:00', src_out='0:02:00')]
    monkeypatch.setattr(
        'scripts.archive_timeline_songlists._group_all_timeline_pairs', lambda _: {source: times}
    )
    sources = [{'video_id': source, 'clip_date': '2026-11-27',
                'import_expected_count': 1, 'short_slice_events': []}]
    draft = archive_from_posts(tmp_path, 31, sources,
                               {source: ({}, PostReceipt(1, 'BV1234567890', 55))},
                               {source: ['01. トワ - 澄花']})
    assert draft.posted_archive_only
    assert validate(draft, tmp_path, sources, 31) == (1, 0, 0, 0)
    assert '正式稿件：BV1234567890' in draft.body.decode('utf-8')
