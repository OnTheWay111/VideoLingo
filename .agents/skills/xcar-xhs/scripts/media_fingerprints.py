"""已发布视频永久指纹。精确重复按文件拦截，相似画面只提示复核。"""
import datetime
import json
import math
import re
import statistics
import subprocess
from pathlib import Path

from candidate_review import file_digest
from publication_runtime import atomic_writer
from publish_history import locked_history

SAMPLES = 5
SIDE = 32
# 二维 DCT 的最低 8 × 8 个系数。使用标准库，采集环境只需已有的 FFmpeg。
COS = [[math.cos(math.pi * (x + .5) * k / SIDE) for x in range(SIDE)] for k in range(8)]


def frame_phash(pixels):
    horizontal = [[sum(a*b for a, b in zip(row, cos)) for cos in COS]
                  for row in (pixels[i:i+SIDE] for i in range(0, len(pixels), SIDE))]
    coefficients = [sum(a*b for a, b in zip(col, cos))
                    for col in zip(*horizontal) for cos in COS]
    threshold = statistics.median(coefficients[1:])
    return '%016x' % sum(1 << i for i, c in enumerate(coefficients) if c > threshold)


def video_signature(path):
    try:
        return _decode_signature(path)
    except subprocess.CalledProcessError as exc:
        raise ValueError('FFmpeg 无法读取视频指纹：' + str(path)) from exc


def _decode_signature(path):
    duration = float(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)
    ], stderr=subprocess.PIPE, timeout=20))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('视频时长无效')
    # 以归一化时间均匀取样，避免转码改变帧率后错位。
    data = subprocess.check_output([
        'ffmpeg', '-nostdin', '-v', 'error', '-threads', '2', '-i', str(path),
        '-map', '0:v:0', '-an', '-filter_threads', '1', '-vf',
        f'setpts=PTS-STARTPTS,fps={SAMPLES/duration:.10f},scale={SIDE}:{SIDE}:flags=area,format=gray',
        '-frames:v', str(SAMPLES), '-f', 'rawvideo', '-'
    ], stderr=subprocess.PIPE, timeout=90)
    size = SIDE * SIDE
    if len(data) != SAMPLES * size:
        raise ValueError('视频指纹抽帧不足')
    return duration, [frame_phash(data[i:i+size]) for i in range(0, len(data), size)]


def index_path(history_path):
    return Path(history_path).expanduser().resolve().with_name('published_media_fingerprints.jsonl')


def read_index(history_path):
    path = index_path(history_path)
    backup = path.with_suffix('.bak')
    if not path.exists():
        if backup.exists() or path.with_name('published_media_cleanup.json').exists():
            raise ValueError('永久视频指纹库缺失，请先从备份恢复')
        return {}
    # 写入顺序为主库、备份。读取反向取快照，避免并发追加被误判为指纹丢失。
    previous = backup.read_bytes() if backup.exists() else b''
    snapshot = path.read_bytes()
    rows = {}
    for line in snapshot.splitlines():
        row = json.loads(line)
        sid = row['source_id']
        hashes = row['frame_phash']
        if (not sid or sid in rows or row.get('version') != 1
                or not re.fullmatch('[a-f0-9]{64}', row['video_sha256'])
                or not math.isfinite(row['duration']) or row['duration'] <= 0
                or len(hashes) != SAMPLES or any(not re.fullmatch('[a-f0-9]{16}', h) for h in hashes)):
            raise ValueError('永久视频指纹无效或重复：' + str(sid))
        rows[sid] = row
    if not rows:
        raise ValueError('永久视频指纹库异常为空')
    if previous and previous != snapshot:
        try:
            for line in previous.splitlines():
                old = json.loads(line)
                if rows[old['source_id']]['video_sha256'] != old['video_sha256']:
                    raise ValueError('指纹与备份冲突')
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('指纹库或备份损坏，禁止覆盖历史指纹') from exc
    return rows


def write_index(history_path, rows):
    """调用方持有独立写锁。读者通过原子替换只看到完整快照。"""
    path = index_path(history_path)
    with atomic_writer(path) as handle:
        for row in rows.values():
            handle.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
    if read_index(history_path) != rows:
        raise ValueError('指纹库回读不一致，禁止清理')
    with atomic_writer(path.with_suffix('.bak')) as handle:
        handle.write(path.read_text(encoding='utf-8'))


def build_row(record, queued=None):
    sid = str(record['source_id'])
    if not sid or record.get('status') != 'published' or not record.get('video_file'):
        raise ValueError('缺少已发布原帖或视频路径')
    path = Path(record['video_file'])
    if not path.is_file() or not path.stat().st_size:
        raise ValueError('原视频缺失或为空')
    item = (queued or {}).get('item', {})
    expected = (item.get('verification') or {}).get('video_sha256')
    digest = file_digest(path)
    if expected and expected != digest:
        raise ValueError('视频与入池哈希不一致')
    duration, hashes = video_signature(path)
    if file_digest(path) != digest:
        raise ValueError('抽取指纹时视频发生变化')
    return dict(version=1, source_id=sid, source_url=record.get('source_url', ''),
                brand=record.get('brand', ''), model=record.get('model', ''),
                published_at=record.get('published_at') or record.get('recorded_at'),
                video_sha256=digest, duration=duration, frame_phash=hashes,
                indexed_at=datetime.datetime.now(datetime.timezone.utc).isoformat(), cleaned_at=None)


def add_rows(history_path, batch):
    with locked_history(index_path(history_path).with_suffix('.lock'), create=True):
        rows = read_index(history_path)
        for row in batch:
            sid = row['source_id']
            if rows.setdefault(sid, row)['video_sha256'] != row['video_sha256']:
                raise ValueError('同一已发布原帖的指纹发生变化：' + sid)
        if batch:
            write_index(history_path, rows)


def published_media(rows):
    return {row['video_sha256']: sid for sid, row in rows.items()}


def similar_video(path, rows):
    if not rows:
        return None
    duration, hashes = video_signature(path)
    best = None
    for sid, record in rows.items():
        if abs(duration - record['duration']) > max(1, duration * .05):
            continue
        distances = [(int(a, 16) ^ int(b, 16)).bit_count()
                     for a, b in zip(hashes, record['frame_phash'])]
        hits = sum(distance <= 10 for distance in distances)
        if hits >= 4 and (best is None or hits > best['matched_frames']):
            best = dict(source_id=sid, source_url=record.get('source_url', ''), matched_frames=hits)
    return best


def require_distinct_review(entry, result):
    evidence = result.get('distinct_evidence')
    if entry.get('similar_published') and (not isinstance(evidence, str) or not evidence.strip()):
        raise ValueError('画面与已发布视频相似，须在 distinct_evidence 说明不同画面的核验依据')
    if entry.get('similar_published'):
        return dict(similar_published=entry['similar_published'], distinct_evidence=evidence.strip())
    return {}
