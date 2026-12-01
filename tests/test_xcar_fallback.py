import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_brand_catalog import collection_copy
from tests.test_candidate_pipeline import FakeBackend, args_for, pipeline

import fallback_sources
from brand_catalog import coverage
from publication_queue import PublicationQueue


class XBlocked(FakeBackend):
    def search(self, query, cursor, page, out):
        self.searches.append((query, cursor, page))
        raise RuntimeError('X 搜索失败：ProductDisabled (TopTabSrpDenySuspendedUsers)')


def fake_peertube(monkeypatch, *, likes=2):
    uuid = '43a5de02-be5c-4a49-bc27-9ecc85a9e4ba'
    calls = []

    def api(host, path, deadline, params=None, headers=None):
        calls.append((host, path, params))
        if host == 'sepiasearch.org':
            return {'data': [dict(name='Test Motors Echo driving', uuid=uuid, duration=30,
                                  url='https://koreus.tv/videos/watch/' + uuid)]}
        assert host == 'koreus.tv' and path.endswith(uuid)
        return dict(uuid=uuid, name='Test Motors Echo driving', likes=likes, duration=30,
                    publishedAt='2026-10-01', downloadEnabled=True,
                    files=[dict(size=150, resolution={'id': 720},
                                fileDownloadUrl='https://koreus.tv/download/' + uuid + '.mp4')])

    monkeypatch.setattr(fallback_sources, 'get_json', api)
    return 'peertube:' + uuid, calls


def brand_args(tmp_path, **values):
    return args_for(tmp_path, brand='Test Motors', brand_catalog=None, model='Echo', max_pages=1, **values)


def test_x_denial_uses_peertube_and_resumes_review_in_same_job(tmp_path, monkeypatch):
    source_id, calls = fake_peertube(monkeypatch)
    monkeypatch.delenv('XCAR_YOUTUBE_API_KEY', raising=False)
    args = brand_args(tmp_path)
    backend = XBlocked()
    monkeypatch.setattr(fallback_sources, 'acquire', lambda candidate, out, deadline: backend.download(candidate, out)[0])
    first = pipeline.collect_model(args, backend)
    assert first['status'] == 'awaiting_review' and first['pages_used'] == 0
    assert 'TopTabSrpDenySuspendedUsers' in first['fallback']['trigger']
    assert len(calls) == 2
    assert len(backend.searches) == 1
    request_path = Path(first['review_request'])
    state_path = request_path.with_name('collection_state.json')
    original_queries = json.loads(state_path.read_text())['queries']
    assert original_queries
    assert pipeline.collect_model(args, backend)['job_id'] == first['job_id']
    assert len(calls) == 2 and len(backend.searches) == 1

    request = json.loads(request_path.read_text())
    collection_copy(request['items'][source_id], '座舱', '片段展示双环仪表。')
    args.review_file = str(request_path.with_name('review.json'))
    Path(args.review_file).write_text(json.dumps(request))
    result = pipeline.collect_model(args, backend)
    assert result['job_id'] == first['job_id'] and result['status'] == 'complete'
    item, = result['materials']
    assert (item['source_id'], item['source_platform'], item['likes']) == (source_id, 'peertube', 2)
    assert item['replies'] is None and item['reposts'] is None and item['bookmarks'] is None
    queue = PublicationQueue(history_path=args.publish_history)
    entry, = queue.records()
    assert entry['publish_hold'] and entry['collection_only']
    assert queue.select() is None
    assert json.loads(state_path.read_text())['queries'] == original_queries
    assert '未采集' in request_path.with_name('REPORT.md').read_text()
    catalog = {'brand': 'Test Motors', 'founded_year': 1990, 'as_of': '2026-12-01',
               'source': 'https://example.org', 'coverage_gaps': [],
               'models': [{'brand': 'Test Motors', 'brand_aliases': [], 'model': 'Echo',
                           'aliases': [], 'first_year': 1999}]}
    model, = coverage(catalog, args.out, queue.records())['models']
    assert model['source_platform'] == 'peertube' and model['status'] == 'queued'


def test_external_source_with_no_interaction_cannot_fill_task(tmp_path, monkeypatch):
    fake_peertube(monkeypatch, likes=0)
    monkeypatch.delenv('XCAR_YOUTUBE_API_KEY', raising=False)
    backend = XBlocked()
    result = pipeline.collect_model(brand_args(tmp_path), backend)
    assert result['status'] == 'incomplete' and not result['materials']
    assert not backend.downloads


def test_youtube_lead_is_not_a_download_and_does_not_block_peertube(tmp_path, monkeypatch):
    key = 'test-key'
    monkeypatch.setenv('XCAR_YOUTUBE_API_KEY', key)
    source_id, _ = fake_peertube(monkeypatch)
    original = fallback_sources.get_json

    def api(host, path, deadline, params=None, headers=None):
        if host != 'www.googleapis.com':
            return original(host, path, deadline, params, headers)
        assert headers == {'X-Goog-Api-Key': key} and 'key' not in params
        if path.endswith('/search'):
            return {'items': [{'id': {'videoId': '1234567890a'}}]}
        return {'items': [{'id': '1234567890a', 'snippet': {'title': 'Test Motors Echo restoration'},
                           'statistics': {'likeCount': '125'}}]}

    monkeypatch.setattr(fallback_sources, 'get_json', api)
    backend = XBlocked()
    monkeypatch.setattr(fallback_sources, 'acquire', lambda candidate, out, deadline: backend.download(candidate, out)[0])
    result = pipeline.collect_model(brand_args(tmp_path), backend)
    assert result['status'] == 'awaiting_review'
    assert backend.downloads == [source_id]
    yt = result['fallback']['searches']['youtube:Test Motors Echo']['leads']
    assert yt[0]['source_url'] == 'https://www.youtube.com/watch?v=1234567890a'
    assert yt[0]['likes'] == 125 and yt[0]['replies'] is None
    assert key not in json.dumps(result)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='需要视频工具')
def test_import_real_file_deduplicates_different_platform_ids(tmp_path, monkeypatch):
    original = tmp_path / 'echo.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=96x64:r=10',
                    '-t', '1', '-c:v', 'libx264', str(original)], check=True, timeout=10)
    manifest = tmp_path / 'source-files.json'
    common = {'title': 'Test Motors Echo driving', 'file': original.name}
    manifest.write_text(json.dumps([
        {**common, 'platform': 'press', 'source_url': 'https://example.org/press/echo'},
        {**common, 'platform': 'vimeo', 'source_url': 'https://vimeo.com/12345'},
    ]))
    monkeypatch.delenv('XCAR_YOUTUBE_API_KEY', raising=False)
    monkeypatch.setattr(fallback_sources, 'peertube_hits', lambda *args: [])
    backend = XBlocked()
    args = brand_args(tmp_path, source_file=str(manifest))
    pending = pipeline.collect_model(args, backend)
    assert not backend.searches and not backend.downloads
    assert pending['status'] == 'awaiting_review'
    assert pending['rejected'][0]['source_id'] == 'vimeo:12345'
    request_path = Path(pending['review_request'])
    request = json.loads(request_path.read_text())
    approved, = request['items'].values()
    assert approved['source']['platform'] == 'press'
    assert 'import_file' not in approved['source']
    assert approved['video']['duration'] == 1
    collection_copy(approved, '座舱', '片段展示双环仪表。')
    args.review_file = str(request_path.with_name('review.json'))
    Path(args.review_file).write_text(json.dumps(request))
    result = pipeline.collect_model(args, backend)
    assert result['status'] == 'complete'
    assert result['materials'][0]['source_platform'] == 'press'
    assert result['materials'][0]['likes'] is None


def test_x_only_keeps_original_route_on_platform_denial(tmp_path, monkeypatch):
    def unexpected(*args):
        pytest.fail('仅 X 模式不应访问备用来源')
    monkeypatch.setattr(fallback_sources, 'peertube_hits', unexpected)
    result = pipeline.collect_model(brand_args(tmp_path, collection_source='x'), XBlocked())
    assert result['status'] == 'incomplete' and 'fallback' not in result


@pytest.fixture(autouse=True)
def completed_priority_discovery(monkeypatch):
    # These tests isolate the downstream collection/review path.
    # Real ordered discovery is exercised in test_collection_source_order.py.
    monkeypatch.setattr('brand_collection.source_discovery', lambda *args: None)
