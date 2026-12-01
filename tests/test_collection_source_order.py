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
