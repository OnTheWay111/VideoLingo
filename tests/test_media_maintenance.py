"""离线验证指纹、跨入口去重和限定范围的本地清理。"""
import datetime
import json
from pathlib import Path

import pytest

from tests.test_candidate_pipeline import FakeBackend, args_for, pipeline, tweet, review_all
from tests.test_brand_catalog import video, collection_copy
from tests.test_xiaohongshu_publisher import finalized_output
import media_fingerprints as fp
import media_maintenance as maintenance
from publication_queue import PublicationQueue
from publish_history import PublishedHistory
from xiaohongshu_publisher import record_result

NOW = datetime.datetime(2026, 12, 14, 8, 0, tzinfo=datetime.timezone.utc)
SIGNATURE = (12.5, ['0123456789abcdef'] * 5)


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.delenv('X_CAR_PUBLISH_QUEUE_FILE', raising=False)
    monkeypatch.setattr(fp, 'video_signature', lambda path: SIGNATURE)
    history = PublishedHistory(tmp_path / 'history.jsonl')
    history.path.touch()
    (tmp_path / 'publish_queue.json').write_text('{"entries":[]}')
    return history


def add_sample(history, sid='old', age=73, status='published', legacy=False):
    root = history.path.parent
    out = root / 'mixed'
    movie = out / 'videos' / (sid + '.mp4')
    frame = out / 'frames' / (sid + '.jpg')
    for f in (movie, frame):
        f.parent.mkdir(exist_ok=True, parents=True)
        f.write_bytes(('video-' + sid).encode())
    stamp = (NOW - datetime.timedelta(hours=age)).isoformat()
    record = dict(status=status, source_id=sid, video_file=str(movie), recorded_at=stamp)
    item = dict(candidate=dict(id=sid), video=dict(file=str(movie)), frames=[dict(file=str(frame))])
    if legacy:
        (out / 'manifest.json').write_text(json.dumps(dict(downloads=[item])))
    else:
        record['published_at'] = stamp
        queue_path = root / 'publish_queue.json'
        pool = json.loads(queue_path.read_text())
        pool['entries'].append(dict(status=status, source_id=sid, item=item, out_dir=str(out)))
        queue_path.write_text(json.dumps(pool))
    with history.path.open('a') as handle:
        handle.write(json.dumps(record) + '\n')
    return movie, frame


def cleanup(history, apply=True):
    return maintenance.cleanup(history, apply=apply, root=history.path.parent, now=NOW)


def test_retention_strict_boundary_legacy_and_idempotent_cleanup(history):
    old = add_sample(history, legacy=True)
    recent = [add_sample(history, 'exact', age=72), add_sample(history, 'recent', age=71),
              add_sample(history, 'uncertain', status='unconfirmed'),
              add_sample(history, 'queued', status='queued')]
    before = history.path.read_bytes()
    with pytest.raises(ValueError, match='未补齐'):
        cleanup(history)
    assert maintenance.backfill(history)['added'] == 3
    preview = cleanup(history, apply=False)
    assert preview['videos'] == preview['frames'] == 1 and all(f.exists() for f in old)
    assert not fp.read_index(history.path)['old']['cleaned_at']
    result = cleanup(history)
    assert result['items'] == preview['items']
    assert not any(f.exists() for f in old)
    assert all(f.exists() for pair in recent for f in pair)
    assert history.path.read_bytes() == before
    assert history.check(source_id='old') and fp.read_index(history.path)['old']['cleaned_at']
    assert fp.index_path(history.path).read_bytes() == fp.index_path(history.path).with_suffix('.bak').read_bytes()
    assert maintenance.backfill(history)['added'] == cleanup(history)['videos'] == 0


@pytest.mark.parametrize('cause', ['hash', 'link', 'shared', 'pending', 'time', 'out', 'changed_status'])
def test_do_not_delete_ambiguous_or_changed_media(history, cause):
    movie, frame = add_sample(history)
    root = history.path.parent
    maintenance.backfill(history)
    if cause == 'hash':
        movie.write_bytes(b'replacement')
    elif cause == 'link':
        frame.rename(root / 'unrelated.jpg')
        frame.symlink_to(root / 'unrelated.jpg')
    elif cause == 'shared':
        pool = root / 'publish_queue.json'
        data = json.loads(pool.read_bytes())
        entry = data['entries'][0]
        data['entries'].append(dict(status='queued', source_id='other', item=dict(frames=entry['item']['frames'])))
        pool.write_text(json.dumps(data))
    elif cause == 'pending':
        check = dict(items={'x': dict(item=dict(video=dict(file=str(movie))))})
        jobs = dict(active=dict(status='awaiting_review', checkpoint=check))
        (root / 'candidate_jobs.pending.json').write_text(json.dumps(dict(jobs=jobs, rejected={})))
    elif cause == 'out':
        pool = root / 'publish_queue.json'
        pool.write_text(pool.read_text().replace(str(frame), str(root / 'frames' / 'unrelated.jpg')))
    else:
        row = history.records()[0]
        row.update({'published_at': 'invalid'} if cause == 'time' else {'status': 'unconfirmed'})
        history.path.write_text(json.dumps(row))
    assert cleanup(history)['videos'] == 0
    assert movie.exists() and frame.exists()


def test_corrupt_index_or_backup_blocks_removal(history):
    movie, frame = add_sample(history)
    maintenance.backfill(history)
    path = fp.index_path(history.path)
    path.with_suffix('.bak').write_text('corrupt')
    with pytest.raises(ValueError, match='备份'):
        cleanup(history)
    path.write_text('bad json')
    with pytest.raises(ValueError):
        cleanup(history)
    assert movie.exists() and frame.exists()


def test_truncated_index_cannot_silently_lose_published_fingerprints(history):
    add_sample(history, 'one')
    add_sample(history, 'two')
    maintenance.backfill(history)
    path = fp.index_path(history.path)
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    with pytest.raises(ValueError, match='禁止覆盖历史指纹'):
        fp.read_index(history.path)
    assert len(path.with_suffix('.bak').read_bytes().splitlines()) == 2


@pytest.mark.parametrize('brand', [False, True])
def test_both_collectors_skip_new_id_identical_bytes_after_legacy_cleanup(history, brand):
    add_sample(history, '1', legacy=True)
    assert maintenance.backfill(history)['indexed'] == 1
    assert cleanup(history)['videos'] == 1
    root = history.path.parent
    args = args_for(root, max_pages=1)
    if brand:
        args.brand, args.model, args.brand_catalog = 'Test Motors', 'Echo', None
        args.collection_source = 'x'
        backend = FakeBackend([([video(2, 'Test Motors Echo', 200)], None)])
    else:
        backend = FakeBackend([([tweet(2)], None)])
    download = backend.download

    def repost(candidate, out):
        item, error = download(candidate, out)
        Path(item['file']).write_bytes(b'video-1')
        return item, error

    backend.download = repost
    if brand:
        result = pipeline.collect_model(args, backend)
        assert result['rejected'][0]['source_id'] == '2'
        assert '同一视频' in result['rejected'][0]['reason']
    else:
        result = pipeline.run_pipeline(args, backend)
        assert result['media_duplicates_skipped'] == 1
    assert backend.downloads == ['2'] and backend.frame_calls == []


@pytest.mark.parametrize('brand', [False, True])
def test_near_match_requires_review_not_automatic_rejection(history, brand):
    add_sample(history, legacy=True)
    maintenance.backfill(history)
    root = history.path.parent
    args = args_for(root, max_pages=1, min_selected=1, top=1)
    if brand:
        args.brand, args.model, args.brand_catalog = 'Test Motors', 'Echo', None
        args.collection_source = 'x'
        backend = FakeBackend([([video(1, 'Test Motors Echo', 200)], None)])
        run = pipeline.collect_model
    else:
        backend = FakeBackend([([tweet(1)], None)])
        run = pipeline.run_pipeline
    pending = run(args, backend)
    path = Path(pending['review_request'])
    assert json.loads(path.read_text())['items']['1']['similar_published']['source_id'] == 'old'
    if brand:
        request = json.loads(path.read_text())
        collection_copy(request['items']['1'], '座舱', '片段展示双环仪表。')
        review = path.parent / 'review.json'
        review.write_text(json.dumps(request))
    else:
        review = Path(review_all(args.out))
        request = json.loads(review.read_text())
    args.review_file = str(review)
    blocked = run(args, backend)
    assert 'distinct_evidence' in str(blocked)
    request['items']['1']['distinct_evidence'] = '已核对原帖，本片拍摄座舱，旧片拍摄车外。'
    review.write_text(json.dumps(request))
    assert run(args, backend)['status'] == 'complete'
    item = PublicationQueue(history_path=history.path).records()[0]['item']
    assert item['verification']['distinct_evidence']


def test_published_registration_stores_signature_and_blocks_direct_enqueue(history):
    out = history.path.parent
    item = finalized_output(out, '2')
    plan = dict(action='publish', source_id='old', title='旧片', video_file=item['video']['file'])
    record_result(out, history, plan=plan)
    original = fp.read_index(history.path)['old']
    assert original['video_sha256'] == item['verification']['video_sha256']
    with pytest.raises(ValueError, match='视频文件已发布'):
        PublicationQueue(history_path=history.path).enqueue([item], out)


def test_index_failure_does_not_undo_confirmed_submission(history, monkeypatch):
    out = history.path.parent
    movie = out / 'test.mp4'
    movie.write_bytes(b'upload')
    plan = dict(action='publish', source_id='old', title='旧片', video_file=str(movie))
    monkeypatch.setattr(fp, 'video_signature', lambda _: (_ for _ in ()).throw(ValueError('bad')))
    receipt = record_result(out, history, plan=plan)
    assert receipt['fingerprint_error'] == 'bad' and history.check('old')['status'] == 'published'
    assert maintenance.backfill(history)['errors'] and movie.exists()


def test_signature_requires_four_near_frames_and_compatible_duration(history):
    distant = 'ffffffffffffffff'
    rows = {'id': dict(duration=12.5, frame_phash=SIGNATURE[1][:3]+[distant, distant])}
    assert fp.similar_video('fake', rows) is None
    rows['id']['frame_phash'][3] = SIGNATURE[1][3]
    assert fp.similar_video('fake', rows)['matched_frames'] == 4
    rows['id']['duration'] = 25
    assert fp.similar_video('fake', rows) is None


def test_interrupted_cleanup_recovers_marker_without_touching_other_files(history, monkeypatch):
    movie, frame = add_sample(history)
    other = add_sample(history, 'recent', age=48)
    maintenance.backfill(history)
    with monkeypatch.context() as interrupted:
        def crash(*args):
            raise OSError('simulated interrupt')
        interrupted.setattr(maintenance, 'write_index', crash)
        with pytest.raises(OSError, match='interrupt'):
            cleanup(history)
    assert not movie.exists() and not frame.exists()
    assert cleanup(history)['recovered'] == ['old']
    assert all(f.exists() for f in other)
    assert fp.read_index(history.path)['old']['cleaned_at']


def test_missing_legacy_files_do_not_break_new_plan(history):
    from xiaohongshu_publisher import build_plan
    movie, frame = add_sample(history, legacy=True)
    maintenance.backfill(history)
    assert cleanup(history)['videos'] == 1
    original = json.loads((movie.parent.parent / 'manifest.json').read_text())['downloads'][0]
    out = history.path.parent
    item = finalized_output(out, '2')
    manifest = out / 'manifest.json'
    saved = json.loads(manifest.read_text())
    saved['downloads'].insert(0, original)
    manifest.write_text(json.dumps(saved))
    assert build_plan(out, None, history)['source_id'] == item['candidate']['id']
