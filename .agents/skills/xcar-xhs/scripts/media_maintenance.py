"""永久指纹补录与已发布媒体清理。"""
import argparse
import concurrent.futures
import datetime
from collections import defaultdict
import json
import subprocess
from pathlib import Path

from candidate_registry import read_registry
from candidate_review import file_digest
from media_fingerprints import add_rows, build_row, index_path, read_index, write_index
from publication_runtime import SubmissionJournal, atomic_json, execution_lock
from publication_queue import PublicationQueue, locked_queue, read_queue
from publish_history import PublishedHistory, default_history_path, locked_history, read_records

WORK_ROOT = Path(__file__).resolve().parents[4] / 'work'
RETENTION = datetime.timedelta(hours=72)


def published(records):
    latest = {str(r.get('source_id') or ''): r for r in records}
    return {sid: row for sid, row in latest.items() if sid and row.get('status') == 'published'}


def backfill(history):
    records = published(history.records())
    queued = {e['source_id']: e for e in PublicationQueue(history_path=history.path).records()}
    rows = read_index(history.path)
    missing = [sid for sid in records if sid not in rows and records[sid].get('video_file')]
    errors, batch = {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
        tasks = {workers.submit(build_row, records[sid], queued.get(sid)): sid for sid in missing}
        for task in concurrent.futures.as_completed(tasks):
            try:
                batch.append(task.result())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors[tasks[task]] = str(exc)
            if len(batch) == 25:
                add_rows(history.path, batch)
                batch.clear()
        if batch:
            add_rows(history.path, batch)
    saved = read_index(history.path)
    return dict(published=len(records), added=len(saved) - len(rows), indexed=len(saved.keys() & records.keys()),
                errors=errors, without_video=[sid for sid in records if not records[sid].get('video_file')])


def media_paths(item):
    video = (item.get('video') or {}).get('file')
    if video:
        yield Path(video)
    for frame in item.get('frames') or []:
        yield Path(frame['file'])


def collect_references(root, history_path, records, entries):
    """路径按引用原帖反查。仍在生产的任务即使原帖相同也要保留文件。"""
    owners = defaultdict(set)

    def track(item, owner):
        for path in media_paths(item):
            owners[path.resolve()].add(owner)

    live = {str(r.get('source_id')): r for r in records}
    for sid, row in live.items():
        if row.get('video_file'):
            owners[Path(row['video_file']).resolve()].add(sid if row.get('status') == 'published' else None)
    for entry in entries:
        track(entry['item'], entry['source_id'] if entry.get('status') == 'published' else None)
    registry = read_registry(history_path.with_name('candidate_jobs.json'))
    for job in registry['jobs'].values():
        if job['status'] not in ('complete', 'cancelled'):
            for entry in (job.get('checkpoint') or {}).get('items', {}).values():
                track(entry['item'], None)
    for path in root.rglob('collection_state.json'):
        if path.parent.name != 'collection':
            continue
        state = json.loads(path.read_bytes())
        receipt = path.with_name('candidate_receipt.json')
        done = receipt.is_file() and json.loads(receipt.read_bytes()).get('status') == 'complete'
        for sid, entry in state['items'].items():
            track(entry['item'], sid if done and entry['status'] == 'approved' else None)
    journal = SubmissionJournal(history_path)
    attempt = journal.read()
    if attempt and attempt['status'] != 'recorded':
        video = attempt.get('plan', {}).get('video_file')
        if video:
            owners[Path(video).resolve()].add(None)
    return owners


def unlink_checked(files):
    # 文件已按抽帧在前、视频在后排序。失败时仍有原片可验，下一轮可以继续。
    for media, stat in files:
        current = media.lstat()
        if (current.st_nlink != 1 or current.st_ino != stat.st_ino or current.st_dev != stat.st_dev
                or current.st_size != stat.st_size or current.st_mtime_ns != stat.st_mtime_ns
                or media.resolve() != media):
            raise ValueError('清理期间文件发生变化')
        media.unlink()


def eligible_files(root, sid, record, row, entry, owners, manifests):
    video = Path(record['video_file'])
    out = video.parent.parent
    if (not video.is_absolute() or video != video.resolve() or not out.is_relative_to(root)
            or video.parent.name != 'videos' or video.suffix.lower() != '.mp4'):
        raise ValueError('视频不在工作区的 videos 目录，或路径包含链接')
    if entry:
        if entry['status'] != 'published' or Path(entry['out_dir']) != out:
            raise ValueError('队列状态或目录不一致')
        item = entry['item']
    else:
        item = manifests.get(out, {}).get(sid)
    if (not item or str(item['candidate']['id']) != sid or Path(item['video']['file']) != video):
        raise ValueError('缺少与发布路径一致的队列或清单记录')
    expected = (item.get('verification') or {}).get('video_sha256')
    if expected and expected != row['video_sha256']:
        raise ValueError('入池指纹与永久指纹冲突')
    # 只枚举审核记录中逐项确认的抽帧。旧任务可能在 supplement/frames 下。
    paths = list(dict.fromkeys(media_paths(item)))
    files = []
    for path in reversed(paths):
        if path != video and (path.parent.name != 'frames' or path.suffix.lower() not in ('.jpg', '.jpeg', '.png')
                              or not path.is_relative_to(out)):
            raise ValueError('抽帧目录或类型异常')
        if path != path.resolve() or path.is_symlink() or owners[path] - {sid}:
            raise ValueError('存在链接、其他素材或未完成任务引用')
        if not path.exists() and path != video:
            continue
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError('文件缺失、非普通文件或存在硬链接')
        files.append((path, path.stat()))
    if file_digest(video) != row['video_sha256']:
        raise ValueError('视频文件与永久指纹不一致')
    return files


def cleanup_locked(history_path, records, entries, root, now, apply):
    rows = read_index(history_path)
    confirmed = published(records)
    managed = {sid: rec for sid, rec in confirmed.items() if rec.get('video_file')}
    missing = managed.keys() - rows.keys()
    if missing:
        raise ValueError('视频指纹未补齐，禁止清理：' + ', '.join(sorted(missing)))
    path = index_path(history_path)
    if managed and path.read_bytes() != path.with_suffix('.bak').read_bytes():
        raise ValueError('指纹库与备份不一致，禁止清理')
    pending = history_path.with_name('published_media_cleanup.pending.json')
    recovered = []
    if apply and pending.is_file():
        for sid, attempt in json.loads(pending.read_bytes()).items():
            if (sid in managed and not rows[sid].get('cleaned_at')
                    and attempt['video'] == managed[sid]['video_file']
                    and attempt['video_sha256'] == rows[sid]['video_sha256']
                    and not Path(attempt['video']).exists()):
                rows[sid]['cleaned_at'] = attempt['at']
                recovered.append(sid)
        if recovered:
            write_index(history_path, rows)
        pending.unlink()
    queue = {e['source_id']: e for e in entries}
    report = dict(dry_run=not apply, checked_at=now.isoformat(), published=len(confirmed),
                  indexed=len(confirmed.keys() & rows.keys()), retained=0, already_cleaned=0,
                  videos=0, frames=0, bytes=0, recovered=recovered, skipped={}, items=[])
    targets = {}
    for sid, rec in managed.items():
        row = rows[sid]
        if row.get('cleaned_at'):
            report['already_cleaned'] += 1
            continue
        stamp = rec.get('published_at') or rec.get('recorded_at')
        try:
            published_at = datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if (published_at.tzinfo is None or stamp != row['published_at']
                    or rec.get('submission_status') not in (None, 'confirmed')):
                raise ValueError('未确认发布或时间不一致')
            if now - published_at <= RETENTION:
                report['retained'] += 1
                continue
        except (ValueError, AttributeError) as exc:
            report['skipped'][sid] = str(exc)
            continue
        targets[sid] = rec
    if not targets:
        return report

    owners = collect_references(root, history_path, records, entries)
    manifests = {}
    for rec in targets.values():
        out = Path(rec['video_file']).parent.parent
        manifest = out / 'manifest.json'
        if out in manifests or not out.resolve().is_relative_to(root) or not manifest.is_file():
            continue
        manifests[out] = {}
        for item in json.loads(manifest.read_bytes()).get('downloads', []):
            source = str(item['candidate']['id'])
            manifests[out][source] = item
            for path in media_paths(item):
                owners[path.resolve()].add(source)

    plan = {}
    for sid, rec in targets.items():
        try:
            plan[sid] = eligible_files(root, sid, rec, rows[sid], queue.get(sid), owners, manifests)
        except (OSError, ValueError) as exc:
            report['skipped'][sid] = str(exc)

    # 持久化待清理清单后才可删原件，进程异常退出时可以核对已完成的部分。
    if apply and plan:
        atomic_json(pending, {sid: dict(at=now.isoformat(), video=str(files[-1][0]),
                                       video_sha256=rows[sid]['video_sha256'])
                              for sid, files in plan.items()})
    for sid, files in plan.items():
        try:
            if apply:
                unlink_checked(files)
                rows[sid]['cleaned_at'] = now.isoformat()
            size = sum(stat.st_size for _, stat in files)
            report['items'].append(dict(source_id=sid, published_at=rows[sid]['published_at'],
                                        files=[str(f) for f, _ in files], bytes=size))
            report['frames'] += len(files) - 1
            report['videos'] += 1
            report['bytes'] += size
        except (OSError, ValueError) as exc:
            report['skipped'][sid] = str(exc)
    if apply and report['items']:
        write_index(history_path, rows)
        atomic_json(history_path.with_name('published_media_cleanup.json'), report)
    if apply and plan:
        pending.unlink()
    return report


def cleanup(history, *, apply=False, root=WORK_ROOT, now=None):
    root = Path(root)
    if root.resolve() != root or not root.is_dir():
        raise ValueError('素材工作目录不存在或是符号链接')
    path = history.path
    queue = PublicationQueue(history_path=path)
    # 和发布、常规采集、队列更新、历史及指纹写入共用相同的锁。
    with locked_history(path.with_name('candidate_jobs.lock'), create=True), execution_lock(path), \
            locked_queue(queue.path) as pool, locked_history(path) as log, \
            locked_history(index_path(path).with_suffix('.lock'), create=True):
        if pool is None or log is None:
            raise ValueError('找不到队列或发布历史，禁止清理')
        return cleanup_locked(path, read_records(log), read_queue(pool)['entries'], root,
                              now or datetime.datetime.now(datetime.timezone.utc), apply)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history-file', default=str(default_history_path()))
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--backfill-only', action='store_true')
    actions.add_argument('--dry-run', action='store_true', help='默认只预览，不补录、不删除')
    actions.add_argument('--apply', action='store_true', help='补齐指纹并清理已发布严格超过 72 小时的本地媒体')
    parser.add_argument('--details', action='store_true', help='列出每个视频及其抽帧路径')
    args = parser.parse_args(argv)
    history = PublishedHistory(args.history_file)
    try:
        result = {}
        if args.backfill_only or args.apply:
            result = backfill(history)
        if not args.backfill_only and not result.get('errors'):
            result = cleanup(history, apply=args.apply)
            if not args.details:
                result.pop('items')
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get('errors') or result.get('skipped') else 0
    except (OSError, ValueError, KeyError, RuntimeError, TypeError) as exc:
        print(json.dumps(dict(status='blocked', error=str(exc)), ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
