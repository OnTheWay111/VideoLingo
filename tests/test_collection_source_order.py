import json
from pathlib import Path

import pytest
from tests.test_xcar_fallback import brand_args, XBlocked, fake_peertube
from tests.test_candidate_pipeline import pipeline
import fallback_sources


def test_order_resume_and_no_x_before_discovery(tmp_path, monkeypatch):
    fake_peertube(monkeypatch, likes=0)
    monkeypatch.delenv('XCAR_YOUTUBE_API_KEY', raising=False)
    backend = XBlocked()
    args = brand_args(tmp_path, collection_source='auto')
    first = pipeline.collect_model(args, backend)
    assert first['current_source'] == 'tiktok' and not backend.searches
    job = first['job_id']
    assert pipeline.collect_model(args, backend)['job_id'] == job
    evidence = tmp_path / 'discovery.json'
    args.source_discovery_file = str(evidence)
    def save(platform):
        evidence.write_text(json.dumps(dict(job_id=job, platform=platform, status='exhausted',
            evidence=[dict(query='Test Motors Echo', url='https://example.org/search', result='无匹配原件')])) )
    save('instagram')
    with pytest.raises(ValueError, match='不得跳过'):
        pipeline.collect_model(args, backend)
    for platform, following in [('tiktok', 'youtube_shorts'), ('youtube_shorts', 'instagram')]:
        save(platform)
        result = pipeline.collect_model(args, backend)
        assert result['current_source'] == following and not backend.searches
        assert pipeline.collect_model(args, backend)['current_source'] == following
    save('instagram')
    result = pipeline.collect_model(args, backend)
    assert len(backend.searches) == 1
    assert list(result['source_discovery']) == ['tiktok', 'youtube_shorts', 'instagram']
    assert result['job_id'] == job


def test_shorts_import_identity_and_reject_watch_url(tmp_path):
    row = dict(platform='youtube_shorts', source_url='https://www.youtube.com/shorts/Abcdef12345',
               title='Test Motors Echo', file='echo.mp4')
    parsed = fallback_sources.local_entry(row, tmp_path)
    assert parsed['id'] == 'youtube_shorts:Abcdef12345'
    assert parsed['likes'] is None
    row['source_url'] = 'https://www.youtube.com/watch?v=Abcdef12345'
    with pytest.raises(ValueError):
        fallback_sources.local_entry(row, tmp_path)


def test_approved_import_does_not_restart_discovery_on_resume(tmp_path, monkeypatch):
    from tests.test_brand_catalog import collection_copy
    backend = XBlocked()
    args = brand_args(tmp_path, collection_source='auto')
    first = pipeline.collect_model(args, backend)
    assert first['current_source'] == 'tiktok'
    manifest = tmp_path / 'imports.json'
    manifest.write_text(json.dumps([dict(platform='tiktok', title='Test Motors Echo driving',
                                        source_url='https://www.tiktok.com/@test/video/123456789',
                                        file='echo.mp4')]))
    monkeypatch.setattr(fallback_sources, 'acquire', lambda row, out, deadline: backend.download(row, out)[0])
    args.source_file = str(manifest)
    pending = pipeline.collect_model(args, backend)
    request = json.loads(Path(pending['review_request']).read_text())
    collection_copy(next(iter(request['items'].values())), '车门', '片段展示无框车门。')
    args.source_file = None
    args.review_file = tmp_path / 'review.json'
    args.review_file.write_text(json.dumps(request))
    completed = pipeline.collect_model(args, backend)
    assert completed['status'] == 'complete'
    args.review_file = None
    resumed = pipeline.collect_model(args, backend)
    assert resumed['status'] == 'complete' and resumed['materials'] == completed['materials']
    assert not backend.searches and len(backend.downloads) == 1
