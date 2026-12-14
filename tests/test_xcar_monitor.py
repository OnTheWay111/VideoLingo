"""xcar-xhs 监控聚合与 Token 用量账本测试。"""

import datetime
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / '.agents/skills/xcar-xhs/scripts'))

from monitor import MonitorData
from monitor_telemetry import record_event, record_usage
from monitor_service import LABEL, MONITOR_SCRIPT, PROJECT_ROOT, service_definition, service_target


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def test_snapshot_uses_shanghai_day_and_real_records(tmp_path):
    queue = tmp_path / 'publish_queue.json'
    history = tmp_path / 'published_videos.jsonl'
    events = tmp_path / 'monitor_events.jsonl'
    usage = tmp_path / 'token_usage.jsonl'
    jobs = tmp_path / 'candidate_jobs.json'
    write_json(queue, {'version': 1, 'entries': [{
        'source_id': 'candidate-1', 'status': 'queued', 'publish_hold': True,
        'enqueued_at': '2026-11-15T16:15:00+00:00', 'title': '真实候选', 'score': 88,
        'brand': 'BMW',
        'item': {'candidate_job_id': 'job-1', 'candidate': {
            'id': 'candidate-1', 'url': 'https://x.com/car/status/candidate-1'}},
    }]})
    history.write_text(json.dumps({
        'source_id': 'published-1', 'status': 'published', 'title': '真实发布',
        'brand': '宝马',
        'published_at': '2026-11-16T01:00:00+00:00', 'note_url_pending': True,
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    write_json(jobs, {'jobs': {'job-1': {
        'status': 'awaiting_review', 'target': 3, 'updated_at': '2026-11-16T02:00:00+00:00',
        'plan': {'series_label': 'JDM 稀有车型'},
        'checkpoint': {'phase': 'collecting', 'pages': 2, 'downloads': 3,
                       'items': {'candidate-1': {'status': 'awaiting_review'}}},
    }}})
    record_event('candidate', 'search_filter', 'job-1', event_id='event-1',
                 occurred_at='2026-11-16T00:00:00+00:00', path=events)
    record_usage({
        'request_id': 'request-1', 'flow': 'candidate', 'stage': 'visual_fact_review',
        'job_id': 'job-1', 'input_tokens': 100, 'cached_input_tokens': 40,
        'output_tokens': 20, 'reasoning_tokens': 5,
        'completed_at': '2026-11-16T00:30:00+00:00',
    }, usage)

    snapshot = MonitorData(queue, history, events, usage).snapshot('2026-11-16')

    assert snapshot['summary'] == {
        'candidate_count': 1, 'published_count': 1,
        'pending_pool_count': 1, 'available_pool_count': 0, 'held_pool_count': 1,
        'published_links_available': 0, 'published_links_pending': 1,
    }
    assert snapshot['token']['candidate']['total_tokens'] == 120
    assert snapshot['token']['candidate']['coverage'] == 'partial'
    assert snapshot['candidate_items'][0]['job_token_usage'] == 120
    assert snapshot['stages']['candidate'][1]['count'] == 1
    assert snapshot['active_tasks'][0]['current_stage'] == 'visual_fact_review'
    assert snapshot['active_tasks'][0]['progress']['awaiting_review'] == 1
    assert snapshot['brand_stats'] == [{
        'key': 'bmw', 'brand': 'BMW', 'candidate_count': 1, 'published_count': 1,
    }]
    detail = MonitorData(queue, history, events, usage).snapshot('2026-11-16', 'bmw')['brand_detail']
    assert detail['brand'] == 'BMW'
    assert [(item['kind'], item['source_id']) for item in detail['items']] == [
        ('candidate', 'candidate-1'), ('published', 'published-1'),
    ]
    assert snapshot['pending_pool_items'][0] == {
        'publish_hold': True,
        'source_id': 'candidate-1', 'status': 'queued', 'title': '真实候选',
        'body': '', 'topics': [], 'likes': None, 'replies': None, 'reposts': None,
        'source_url': 'https://x.com/car/status/candidate-1', 'out_dir': '',
        'directory_name': '', 'enqueued_at': '2026-11-15T16:15:00+00:00',
    }


def test_page_snapshot_skips_job_registry_and_preserves_statistics(tmp_path, monkeypatch):
    data = MonitorData(tmp_path / 'queue.json', tmp_path / 'history.jsonl',
                       tmp_path / 'events.jsonl', tmp_path / 'usage.jsonl')
    write_json(data.queue_file, {'entries': [{'status': 'planned', 'brand': 'BMW',
                                            'enqueued_at': '2026-11-16T01:00:00Z'}]})
    full = data.snapshot('2026-11-16', 'bmw')
    assert full.pop('active_tasks')
    monkeypatch.setattr('monitor.read_registry', lambda path: pytest.fail('页面不应读取候选任务'))
    page = data.snapshot('2026-11-16', 'bmw', include_tasks=False)
    for snapshot in (full, page):
        snapshot.pop('generated_at')
    assert page == full


def test_active_tasks_group_events_in_one_pass():
    jobs = {'a': {}, 'b': {}, 'c': {'status': 'complete'}}
    events = iter([
        {'job_id': 'a', 'stage': 'search_filter'},
        {'job_id': 'b', 'stage': 'download_frames'},
        {'job_id': 'b', 'stage': 'download_frames'},
        {'job_id': 'a', 'stage': 'download_frames', 'status': 'failed'},
        {'job_id': 'b', 'stage': 'search_filter', 'status': 'blocked'},
    ])
    tasks = MonitorData()._active_tasks(jobs, [], events)
    assert {task['id']: task['completed_stages'] for task in tasks} == {
        'a': ['search_filter'], 'b': ['download_frames'],
    }


def test_open_candidate_directory_only_allows_waiting_queue_entry(tmp_path):
    folder = tmp_path / 'finder-output'
    folder.mkdir()
    videos = folder / 'videos'
    videos.mkdir()
    queue = tmp_path / 'publish_queue.json'
    write_json(queue, {'version': 1, 'entries': [
        {'source_id': 'waiting', 'status': 'queued', 'out_dir': str(folder)},
        {'source_id': 'done', 'status': 'published', 'out_dir': str(folder)},
    ]})
    opened = []
    data = MonitorData(queue, tmp_path / 'history.jsonl',
                       tmp_path / 'events.jsonl', tmp_path / 'usage.jsonl')

    assert data.open_candidate_directory('waiting', opened.append)['folder'] == str(videos)
    assert opened == [videos]
    with pytest.raises(ValueError, match='没有该待发布视频'):
        data.open_candidate_directory('done', opened.append)


def test_usage_is_idempotent_and_never_double_counts_subsets(tmp_path):
    path = tmp_path / 'usage.jsonl'
    value = {
        'request_id': 'same-request', 'flow': 'publish', 'stage': 'result_verify',
        'input_tokens': 100, 'cached_input_tokens': 80, 'output_tokens': 25,
        'reasoning_tokens': 10, 'total_tokens': 125,
        'completed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    assert record_usage(value, path)[1] is True
    assert record_usage(value, path)[1] is False
    retry_without_original_time = dict(value)
    retry_without_original_time.pop('completed_at')
    assert record_usage(retry_without_original_time, path)[1] is False
    snapshot = MonitorData(tmp_path / 'queue.json', tmp_path / 'history.jsonl',
                           tmp_path / 'events.jsonl', path).snapshot()
    assert snapshot['token']['publish']['total_tokens'] == 125
    assert snapshot['token']['publish']['stages'][2]['cached_input_tokens'] == 80
    assert snapshot['token']['publish']['stages'][2]['reasoning_tokens'] == 10


def test_usage_rejects_invalid_stage_and_cached_over_input(tmp_path):
    with pytest.raises(ValueError, match='有效阶段'):
        record_usage({'request_id': 'bad', 'flow': 'candidate', 'stage': 'publish',
                      'input_tokens': 1, 'output_tokens': 1}, tmp_path / 'usage.jsonl')
    with pytest.raises(ValueError, match='不能大于'):
        record_usage({'request_id': 'bad-2', 'flow': 'candidate', 'stage': 'search_filter',
                      'input_tokens': 1, 'cached_input_tokens': 2, 'output_tokens': 1},
                     tmp_path / 'usage.jsonl')


def test_launchd_service_definition_keeps_monitor_alive():
    definition = service_definition('/opt/example/python3')
    assert definition['Label'] == LABEL
    assert definition['RunAtLoad'] is True
    assert definition['KeepAlive'] is True
    assert definition['WorkingDirectory'] == str(PROJECT_ROOT)
    assert definition['ProgramArguments'] == [
        '/opt/example/python3', str(MONITOR_SCRIPT),
        '--host', '127.0.0.1', '--port', '8769',
    ]
    assert service_target(501) == 'gui/501/' + LABEL


def test_monitor_page_replaces_active_tasks_with_brand_statistics():
    html = (Path(__file__).parents[1] / 'docs/design/xcar-monitor/index.html').read_text()

    assert '执行中的任务' not in html
    assert 'include_tasks=0' in html
    assert '当日业务环节' not in html
    assert 'Token 分阶段' not in html
    assert 'renderFlow' not in html
    assert 'data-flow' not in html
    assert '品牌维度统计' in html
    assert 'data-tab="brand"' in html
    assert 'data-tab="candidate"' in html
    assert 'data-tab="publish"' in html
    assert 'id="brand-table"' in html
    assert 'id="daily-table" hidden' in html
    assert '<th>品牌</th><th>候选池数量</th><th>已发布数量</th>' in html
    assert 'href="/brand?brand=${encodeURIComponent(item.key)}"' in html
    assert '查看该品牌的候选池与已发布视频' in html
