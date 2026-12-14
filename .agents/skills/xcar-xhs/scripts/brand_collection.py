"""逐车型下载、审核及保留入池，同车型可收录多条实车视频。"""
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import brand_catalog
import fallback_sources
import finder
from candidate_review import file_digest, validate_collection_review
from content_policy import (BRAND_SERIES, collection_source_rejection, compact_video_title,
                            normalized, overlong_media_reason, strip_repeated_discussion)
from finalize import (TABLE_HEADER, TABLE_SEPARATOR, apply_publish_content, candidate_result,
                      normalize_publish, render_row)
from publication_queue import PublicationQueue, collection_media_duplicate
from publication_runtime import atomic_json
from media_fingerprints import published_media, read_index, require_distinct_review, similar_video
from publish_history import PublishedHistory, locked_history, match_record
from query_schedule import search_text


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


def collection_target(args):
    if not args.model or bool(args.brand) == bool(args.brand_catalog):
        raise ValueError('指定 --model，并选择 --brand 或 --brand-catalog')
    if args.brand:
        return dict(brand=args.brand, model=args.model, brand_aliases=[], aliases=[])
    catalog = brand_catalog.read_catalog(args.brand_catalog)
    for target in catalog['models']:
        if normalized(target['model']) == normalized(args.model):
            return target
    raise ValueError('名录没有该车型：' + args.model)


def prepare_review(entry, out, backend, known_media, fingerprints):
    item = entry['item']
    path = Path(item['video']['file'])
    if not path.is_file() or not path.stat().st_size:
        raise ValueError('采集视频文件缺失或为空')
    digest = file_digest(path)
    duplicate = known_media.get(digest)
    if duplicate and duplicate != item['candidate']['id']:
        entry.update(status='rejected', reason='与原帖 ' + duplicate + ' 为同一视频文件')
        return
    entry['video_sha256'] = digest
    entry['similar_published'] = similar_video(path, fingerprints)
    item['frames'] = item.get('frames') or backend.frames(item, out)
    if not item['frames']:
        raise ValueError('未取得可供审核的抽帧')
    known_media[digest] = item['candidate']['id']
    item['candidate'].pop('download_url', None)
    item['candidate'].pop('import_file', None)
    entry.update(status='awaiting_review')
    entry.pop('error', None)


def review_items(state, review):
    if not isinstance(review, dict) or review.get('job_id') != state['job_id']:
        raise ValueError('审核文件缺失或 job_id 不匹配')
    decisions = review.get('items')
    if not isinstance(decisions, dict):
        raise ValueError('审核 items 必须以原帖 ID 为键')
    unknown = decisions.keys() - state['items'].keys()
    if unknown:
        raise ValueError('审核包含未知候选：' + '、'.join(sorted(unknown)))
    errors = {}
    target = state['target']
    for source_id, result in decisions.items():
        entry = state['items'][source_id]
        correcting = (entry['status'] == 'approved' and isinstance(result, dict)
                      and result.get('decision') == 'rejected')
        if entry['status'] != 'awaiting_review' and not correcting:
            continue
        try:
            if not isinstance(result, dict):
                raise ValueError('逐条审核须填写为对象')
            if result.get('decision') == 'pending':
                continue
            if (result.get('video_sha256') != entry['video_sha256']
                    or file_digest(entry['item']['video']['file']) != entry['video_sha256']):
                raise ValueError('审核素材哈希不匹配')
            if result.get('decision') == 'rejected':
                reason = result.get('reason')
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError('淘汰必须填写原因')
                entry.update(status='rejected', reason=reason.strip())
                continue
            if result.get('decision') != 'approved':
                raise ValueError('审核 decision 必须为 approved、rejected 或 pending')
            evidence = require_distinct_review(entry, result)
            raw_copy = result.get('publish')
            if not isinstance(raw_copy, dict) or not raw_copy.get('topics'):
                raise ValueError('必须显式填写话题')
            if not all(isinstance(raw_copy.get(key), str) for key in ('title', 'body')):
                raise ValueError('标题和正文必须是字符串')
            content = normalize_publish({source_id: {**raw_copy, 'score_breakdown': None}})
            copy = content[source_id]
            if not brand_catalog.matches_identity(target, copy):
                raise ValueError('审核车型与任务不符。请核实具体版本，或淘汰并说明原因')
            copy.update(brand=target['brand'], model=target['model'],
                        title=compact_video_title(copy['title']),
                        body=strip_repeated_discussion(copy['body'], copy['discussion_question']))
            if target.get('first_year') is not None:
                copy['first_year'] = target['first_year']
            item = dict(entry['item'])
            item['topic_series_id'] = BRAND_SERIES
            apply_publish_content([item], content)
            item['verification'] = dict(result.get('verification') or {}, status='approved',
                                        video_sha256=entry['video_sha256'], **evidence)
            validate_collection_review(item, target)
            item['body'] = candidate_result(item)['body']
            entry.update(status='approved', item=item)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors[source_id] = str(exc)
    return errors


def review_request(state, out):
    items = {}
    target = state['target']
    for source_id, entry in state['items'].items():
        if entry['status'] != 'awaiting_review':
            continue
        item = entry['item']
        items[source_id] = dict(
            source=item['candidate'], video=item['video'], frames=item['frames'],
            video_sha256=entry['video_sha256'], decision='pending', reason='',
            publish=dict(brand=target['brand'], model=target['model'], first_year=target.get('first_year'),
                         title='', title_detail='', body='', topics=[], verifiable_fact='', fact_source='',
                         discussion_question='', file_topic=''),
            verification=dict(presentation='', visual_evidence='', fact_evidence=''),
        )
        if entry.get('similar_published'):
            items[source_id].update(similar_published=entry['similar_published'], distinct_evidence='')
    if not items:
        return None
    path = out / 'review_request.json'
    atomic_json(path, dict(job_id=state['job_id'], brand_target=target, items=items))
    return str(path)


def fallback_queries(target):
    brand, model = target['brand'], target['model']
    names = [model, *target['aliases']]
    return list(dict.fromkeys(name if brand_catalog.matches_caption(
        dict(model=brand, aliases=target['brand_aliases']), name) else f'{brand} {name}'
        for name in names))[:2]


def collect_alternates(args, state, add_candidate, matches, deadline, checkpoint):
    fallback = state['fallback']
    for row in fallback_sources.local_entries(getattr(args, 'source_file', None)):
        add_candidate(row, external=True)
    checkpoint()
    if getattr(args, 'source_file', None):
        return

    def remember(platform, query, status, **result):
        fallback['searches'][platform + ':' + query] = dict(
            platform=platform, query=query, status=status, **result)
        checkpoint()

    key = os.environ.get(fallback_sources.YOUTUBE_KEY)
    alternate_budget = min(args.max_pages or brand_catalog.DEFAULT_MODEL_PAGE_LIMIT, 2)
    for query in fallback_queries(state['target'])[:alternate_budget]:
        if time.monotonic() >= deadline:
            break
        for platform in ('youtube', 'peertube'):
            record = fallback['searches'].get(platform + ':' + query)
            if (record and (record['status'] == 'ok' or not getattr(args, 'retry_failed', False))
                    or platform == 'youtube' and not key or time.monotonic() >= deadline):
                continue
            errors, count = [], 0
            try:
                if platform == 'youtube':
                    leads = fallback_sources.youtube_leads(query, deadline, key)
                    relevant = [lead for lead in leads if matches(lead['title'] + ' ' + lead.pop('description'))
                                and (not args.since or lead['date'] >= args.since)]
                    remember(platform, query, 'ok', leads=relevant)
                    continue
                hits = fallback_sources.peertube_hits(query, deadline)
                matching = [hit for hit in hits if matches(hit['text']) and
                            (not hit.get('duration') or hit['duration'] <= args.max_duration)]
                for hit in matching[:5]:
                    try:
                        row = fallback_sources.peertube_video(hit, deadline, args.max_height)
                    except fallback_sources.NETWORK_ERRORS as exc:
                        errors.append(str(exc))
                        continue
                    if row and add_candidate(row, external=True):
                        count += 1
                remember(platform, query, 'failed' if errors else 'ok',
                         matched=len(matching), discovered=count, errors=errors)
            except fallback_sources.NETWORK_ERRORS as exc:
                remember(platform, query, 'failed', error=str(exc))


SOURCE_ORDER = ('tiktok', 'youtube_shorts', 'instagram', 'x')


def source_discovery(args, state, out, checkpoint):
    """Agent performs web discovery; only evidenced terminal results advance the order."""
    progress = state.setdefault('source_discovery', {})
    report_path = getattr(args, 'source_discovery_file', None)
    if report_path:
        report = read_json(Path(report_path))
        if not isinstance(report, dict) or report.get('job_id') != state['job_id']:
            raise ValueError('来源检索记录 job_id 不匹配')
        platform = report.get('platform')
        if platform not in SOURCE_ORDER[:-1]:
            raise ValueError('未知顺序采集平台')
        current = next((p for p in SOURCE_ORDER[:-1] if p not in progress), None)
        if platform != current and report != progress.get(platform):
            raise ValueError('来源检索记录必须对应当前平台，不得跳过前序平台')
        if report.get('status') not in ('exhausted', 'unavailable'):
            raise ValueError('只有已检索耗尽或确实不可用的平台可继续下一来源')
        evidence = report.get('evidence')
        if not isinstance(evidence, list) or not evidence or not all(
                isinstance(e, dict) and isinstance(e.get('query'), str) and e['query'].strip()
                and isinstance(e.get('url'), str) and e['url'].startswith('https://')
                and isinstance(e.get('result'), str) and e['result'].strip() for e in evidence):
            raise ValueError('来源检索记录须包含真实 query、url、result 证据')
        progress[platform] = report
        checkpoint()
    current = next((p for p in SOURCE_ORDER[:-1] if p not in progress), None)
    if current is None:
        return None
    request = dict(job_id=state['job_id'], platform=current, source_order=list(SOURCE_ORDER),
                   target=state['target'], queries=fallback_queries(state['target']),
                   instructions='检索当前平台实车短视频；取得开放原件后用 --source-file 导入并审核。'
                   '只有实际耗尽或不可用时提交 --source-discovery-file，继续下一平台。')
    path = out / 'source_discovery_request.json'
    atomic_json(path, request)
    return dict(status='awaiting_source_discovery', job_id=state['job_id'],
                source_order=list(SOURCE_ORDER), current_source=current,
                source_discovery=dict(progress), source_discovery_request=str(path),
                pages_used=state['pages_used'], materials=[], rejected=[], failures=[], published=0)


def collect_model(args, backend):
    target = collection_target(args)
    out = brand_catalog.model_dir(args.out, target) / 'collection'
    queue = PublicationQueue(history_path=args.publish_history)
    history = PublishedHistory(args.publish_history)
    with locked_history(out / 'collection.lock', create=True):
        return collect_locked(args, backend, out, target, queue, history)


def collect_locked(args, backend, out, target, queue, history):
    state_path = out / 'collection_state.json'
    receipt_path = out / 'candidate_receipt.json'
    state = read_json(state_path)
    pool = {entry['source_id']: entry for entry in queue.records()}
    records = history.records()
    if state is None:
        if args.review_file:
            raise ValueError('请先运行采集命令生成审核请求')
        legacy = read_json(receipt_path, {})
        queries = [(query, None, 1) for query in brand_catalog.model_plan(target)['queries']]
        search_done = legacy.get('status') == 'complete'
        state = dict(job_id=uuid.uuid4().hex, target=target, queue_file=str(queue.path),
                     history_file=str(history.path), since=args.since,
                     pages_used=legacy.get('pages_used', 0) if search_done else 0,
                     queries=[] if search_done else queries, items={})
        for source_id, entry in pool.items():
            if (entry.get('status') == 'queued' and entry.get('collection_only')
                    and entry.get('out_dir') == str(out)):
                state['items'][source_id] = dict(status='downloaded', item=entry['item'],
                                                revision=entry.get('revision', 1))
    elif (state['target'] != target or state['queue_file'] != str(queue.path)
          or state['history_file'] != str(history.path) or state['since'] != args.since):
        raise ValueError('恢复采集须沿用车型资料、队列、历史及检索起始日期')

    def checkpoint():
        atomic_json(state_path, state)

    deadline = time.monotonic() + args.max_seconds
    failures = []
    mode = getattr(args, 'collection_source', 'auto')
    if mode != 'x' and (mode == 'alternate' or getattr(args, 'source_file', None)):
        state.setdefault('fallback', dict(trigger='直接使用备用来源', searches={}))
    fallback_active = mode != 'x' and 'fallback' in state
    if (mode == 'auto' and not getattr(args, 'source_file', None) and state.get('priority_x_started')
            and state.get('fallback', {}).get('trigger') == '直接使用备用来源'):
        # 保留早先的导入证据，但不能在断点恢复时将正常的 X 检索切回备用来源。
        fallback_active = False
    makes = dict(model=target['brand'], aliases=target['brand_aliases'])

    def matches(text):
        return all(brand_catalog.matches_caption(identity, text) for identity in (makes, target))

    def add_candidate(candidate, external=False):
        source_id = candidate['id']
        if source_id in pool or match_record(records, source_id):
            return False
        if external and (not matches(candidate['text'])
                         or args.since and candidate['date'] < args.since
                         or candidate.get('duration') and candidate['duration'] > args.max_duration):
            return False
        candidate['topic_series_id'] = BRAND_SERIES
        if collection_source_rejection(candidate):
            return False
        existing = state['items'].get(source_id)
        if existing:
            old = existing['item']['candidate']
            if (existing['status'] == 'download_failed' and candidate.get('import_file')
                    and (getattr(args, 'retry_failed', False) or old.get('import_file') != candidate['import_file'])):
                existing.update(status='discovered', item=dict(candidate=candidate))
            return False
        if reason := overlong_media_reason(candidate, args.max_duration):
            state['items'][source_id] = dict(status='skipped', duration_skip=True, reason=reason, item=dict(candidate=candidate))
            return False
        state['items'][source_id] = dict(status='discovered', item=dict(candidate=candidate))
        return True

    page_limit = args.max_pages or brand_catalog.DEFAULT_MODEL_PAGE_LIMIT
    downloads = 0
    if getattr(args, 'query', None):
        # 补充词只入队一次，保留原查询的页码和游标。
        extra = state.setdefault('extra_queries', [])
        known = set(brand_catalog.model_plan(target)['queries']) | set(extra)
        fresh = [q for q in dict.fromkeys(args.query) if q.strip() and q not in known]
        extra.extend(fresh)
        state['queries'][:0] = [(q, None, 1) for q in fresh]
    # 已入池的前序平台原件续跑只回读，不能从第一站重新开始。
    completed_import = (mode == 'auto' and not getattr(args, 'source_file', None)
                        and any(e['status'] == 'approved' and e['item']['candidate'].get('platform')
                                for e in state['items'].values()))
    checkpoint()
    # Existing downloaded media is reviewed first; fresh searches follow the new order.
    retry = {'download_failed': 'discovered', 'frames_failed': 'downloaded'} if getattr(args, 'retry_failed', False) else {}
    has_pending_media = any(e['status'] in ('discovered', 'downloaded', 'awaiting_review') or e['status'] in retry
                            for e in state['items'].values())
    if (mode == 'auto' and not args.review_file and not getattr(args, 'source_file', None)
            and not has_pending_media and not completed_import):
        discovery = source_discovery(args, state, out, checkpoint)
        if discovery:
            atomic_json(receipt_path, discovery)
            return discovery
        # Old fallback checkpoints must not suppress X after the priority platforms.
        if not state.get('priority_x_started'):
            fallback_active = False
            state['priority_x_started'] = True
            checkpoint()
    if args.review_file:
        review = read_json(Path(args.review_file))
        receipt = read_json(receipt_path, {})
        if (receipt.get('status') == 'complete' and isinstance(review, dict)
                and isinstance(review.get('items'), dict)
                and any(state['items'].get(source_id, {}).get('status') == 'approved'
                        and isinstance(result, dict) and result.get('decision') == 'rejected'
                        for source_id, result in review['items'].items())):
            raise ValueError('批次已写回候选池，请通过候选池版本管理撤回素材')
        errors = review_items(state, review)
        failures.extend(dict(source_id=source_id, error=error) for source_id, error in errors.items())
        checkpoint()
    else:
        try:
            while (not has_pending_media and not completed_import and not fallback_active
                   and state['queries'] and state['pages_used'] < page_limit
                   and time.monotonic() < deadline):
                query, cursor, page = state['queries'][0]
                args.operation_timeout = max(1, int(deadline - time.monotonic()))
                tweets, following = backend.search(search_text(query, {'since': args.since}), cursor, page, out)
                added = 0
                for tweet in tweets:
                    source_id = str(tweet.get('id') or '')
                    if not source_id or source_id in pool or source_id in state['items']:
                        continue
                    caption = tweet.get('text') or ''
                    if not matches(caption):
                        continue
                    candidate = finder.normalize(tweet, None, [], False)
                    if candidate and add_candidate(candidate):
                        added += 1
                state['queries'].pop(0)
                empty = state.setdefault('empty_pages', {})
                empty[query] = 0 if added else empty.get(query, 0) + 1
                if following and following != cursor and empty[query] < 2:
                    state['queries'].append((query, following, page + 1))
                state['pages_used'] += 1
                checkpoint()
        except fallback_sources.NETWORK_ERRORS as exc:
            if mode == 'auto' and fallback_sources.x_search_unavailable(exc):
                state.setdefault('fallback', dict(searches={}))
                state['fallback']['trigger'] = str(exc)
                fallback_active = True
                checkpoint()
            else:
                failures.append(dict(error=str(exc)))
        if fallback_active and (getattr(args, 'source_file', None) or not has_pending_media and not completed_import):
            try:
                collect_alternates(args, state, add_candidate, matches, deadline, checkpoint)
            except fallback_sources.NETWORK_ERRORS as exc:
                failures.append(dict(error=str(exc)))
        known_media = {
            digest: source_id for source_id, pooled in pool.items()
            if (digest := (pooled['item'].get('verification') or {}).get('video_sha256'))
        }
        fingerprints = read_index(history.path)
        known_media.update(published_media(fingerprints))
        known_media.update({
            entry['video_sha256']: source_id for source_id, entry in state['items'].items()
            if entry.get('video_sha256') and entry['status'] in ('awaiting_review', 'approved')
        })
        for entry in state['items'].values():
            if entry['status'] in retry:
                entry['status'] = retry[entry['status']]
                entry.pop('error', None)
            candidate = entry['item']['candidate']
            if entry['status'] not in ('discovered', 'downloaded'):
                continue
            if time.monotonic() >= deadline:
                break
            args.operation_timeout = max(1, int(deadline - time.monotonic()))
            try:
                if entry['status'] == 'discovered':
                    if downloads >= args.max_downloads:
                        continue
                    downloads += 1
                    if candidate.get('platform'):
                        video = fallback_sources.acquire(candidate, out, deadline)
                    else:
                        video, error = backend.download(candidate, out)
                        if error or not video:
                            raise ValueError(error or '未取得视频')
                    entry['item']['video'] = video
                    entry['status'] = 'downloaded'
                    checkpoint()
                if entry['item']['video'].get('duration', 0) > args.max_duration:
                    entry.update(status='rejected', reason='素材时长超过上限')
                elif time.monotonic() < deadline:
                    args.operation_timeout = max(1, int(deadline - time.monotonic()))
                    prepare_review(entry, out, backend, known_media, fingerprints)
            except fallback_sources.NETWORK_ERRORS as exc:
                entry['error'] = str(exc)
                entry['status'] = 'download_failed' if entry['status'] == 'discovered' else 'frames_failed'
            checkpoint()

    unfinished = (not completed_import and not fallback_active and state['queries']
                  and state['pages_used'] < page_limit and (mode == 'x' or state.get('priority_x_started')))
    waiting = review_request(state, out)
    for source_id, entry in state['items'].items():
        if entry['status'] in ('discovered', 'downloaded'):
            failures.append(dict(source_id=source_id, error=entry.get('error') or '等待下载或抽帧'))
    if unfinished:
        failures.append(dict(error='检索页尚未处理完，请沿用目录继续'))
    approved = {source_id: entry for source_id, entry in state['items'].items() if entry['status'] == 'approved'}
    retryable = [dict(source_id=sid, error=entry.get('error')) for sid, entry in state['items'].items()
                 if entry['status'] in ('download_failed', 'frames_failed')]
    if retryable and not approved and not waiting:
        failures.append(dict(error='下载或抽帧失败，可用 --retry-failed 续跑'))
    if fallback_active and not approved and not waiting:
        failures.append(dict(error='备用来源尚无已审核素材，可补充开放下载原件后原目录继续'))
    status = 'awaiting_review' if waiting else 'incomplete' if failures else 'complete'
    rejected = [dict(source_id=source_id, reason=entry['reason']) for source_id, entry in state['items'].items()
                if entry['status'] == 'rejected']
    materials = []
    if status == 'complete':
        revisions = {source_id: entry['revision'] for source_id, entry in approved.items() if 'revision' in entry}
        # 重读发布历史，避免把审核期间已发布的原帖计作新增。
        records = history.records()
        if any(match_record(records, source_id) for source_id in approved):
            raise ValueError('审核期间有素材进入发布历史，请核对原帖后恢复')
        known = published_media(read_index(history.path))
        for source_id, entry in list(approved.items()):
            if duplicate := known.get(entry['video_sha256']):
                entry.update(status='rejected', reason='与已发布原帖 ' + duplicate + ' 为同一视频文件')
                rejected.append(dict(source_id=source_id, reason=entry['reason']))
                del approved[source_id]
                checkpoint()
        if approved:
            queue.enqueue([entry['item'] for entry in approved.values()], out, collected=True,
                          collection_revisions=revisions)
        for result in rejected:
            source_id = result['source_id']
            entry = state['items'][source_id]
            if 'revision' in entry and pool.get(source_id, {}).get('status') != 'withdrawn':
                queue.withdraw(source_id, entry['revision'], result['reason'])
        saved = {entry['source_id']: entry for entry in queue.records()} if approved else {}
        for source_id, entry in list(approved.items()):
            stored = saved.get(source_id, {})
            if not stored and (duplicate := collection_media_duplicate(entry['item'], saved.values())):
                entry.update(status='rejected', reason='与原帖 ' + duplicate + ' 为同一视频文件')
                rejected.append(dict(source_id=source_id, reason=entry['reason']))
                del approved[source_id]
                checkpoint()
                continue
            if (stored.get('out_dir') != str(out) or stored.get('status') != 'queued'
                    or not stored.get('collection_only') or stored.get('title') != entry['item']['title']
                    or stored.get('item') != entry['item']):
                raise ValueError('候选池回读与已审核素材不一致：' + source_id)
            materials.append(candidate_result(stored['item']))
        if not materials:
            if fallback_active:
                status = 'incomplete'
                failures.append(dict(error='备用素材已被候选池去重，待补充原件'))
            else:
                status = 'budget_exhausted' if state['pages_used'] >= page_limit else 'exhausted'
        lines = ['# 采集素材列表', '', '已入候选池，未发布。' if materials else '本次无新增素材。', '',
                 TABLE_HEADER.replace('| 标题 |', '| 视频标题 |').replace('| X 链接 |', '| 来源链接 |'),
                 TABLE_SEPARATOR]
        lines.extend(render_row(saved[source_id]['item']) for source_id in approved)
        (out / 'REPORT.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    result = dict(status=status, job_id=state['job_id'], source_order=list(SOURCE_ORDER),
                  source_discovery=state.get('source_discovery', {}), pages_used=state['pages_used'],
                  materials=materials, rejected=rejected, failures=failures, published=0,
                  page_limit=page_limit, download_failures=retryable, downloads_this_run=downloads,
                  duration_skipped=sum('duration_skip' in e for e in state['items'].values()))
    if status == 'budget_exhausted':
        result.update(budget='search_pages', error='已达到该车型搜索页上限，未选到合格素材')
    elif status == 'exhausted':
        result['error'] = '该车型检索式及游标已用尽，可追加 --query 继续'
    if 'fallback' in state:
        result['fallback'] = dict(**state['fallback'], discovery_queries=fallback_queries(target),
                                  download_failures=retryable)
    if waiting:
        result['review_request'] = waiting
    atomic_json(receipt_path, result)
    return result
