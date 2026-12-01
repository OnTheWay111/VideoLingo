"""品牌采集的备用检索、开放下载和已取得文件导入。"""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import finder
from content_policy import COLLECTION_IMPORTED_PLATFORMS


YOUTUBE_KEY = 'XCAR_YOUTUBE_API_KEY'
PEERTUBE_HOSTS = frozenset({'koreus.tv', 'tube.blueben.net', 'makertube.net', 'peertube.tv'})
MAX_MEDIA_BYTES = 128 * 1024 * 1024
LOCAL_SUFFIXES = {'.mp4', '.webm', '.mov', '.mkv', '.m4v', '.ogv'}
UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', re.I)
NETWORK_ERRORS = (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired)


def x_search_unavailable(exc):
    if isinstance(exc, (finder.SessionError, subprocess.TimeoutExpired, TimeoutError, ConnectionError)):
        return True
    return isinstance(exc, RuntimeError) and str(exc).startswith(('X 登录态不可用：', 'X 搜索失败：'))


def https_origin(url):
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.port not in (None, 443)):
        raise ValueError('素材来源须使用标准 HTTPS 链接')
    return parts.hostname


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if https_origin(req.full_url) != https_origin(newurl):
            raise ValueError('备用来源发生跨站重定向')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_public(url, deadline, headers=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('备用来源请求超时')
    host = https_origin(url)
    request = Request(url, headers={'User-Agent': 'VideoLingo-xcar/1.0', **(headers or {})})
    try:
        return build_opener(SameOriginRedirect()).open(request, timeout=min(12, remaining))
    except HTTPError as exc:
        code = exc.code
        exc.close()
        raise RuntimeError(f'{host} 返回 HTTP {code}') from None
    except (URLError, OSError):
        raise RuntimeError(f'{host} 请求失败或超时') from None


def get_json(host, path, deadline, params=None, headers=None):
    url = f'https://{host}{path}'
    if params:
        url += '?' + urlencode(params)
    with open_public(url, deadline, headers) as response:
        return json.loads(response.read(2 * 1024 * 1024 + 1))


def youtube_leads(query, deadline, key):
    host = 'www.googleapis.com'
    headers = {'X-Goog-Api-Key': key}
    result = get_json(host, '/youtube/v3/search', deadline, {
        'part': 'snippet', 'type': 'video', 'q': query, 'maxResults': 10,
    }, headers)
    ids = [entry.get('id', {}).get('videoId', '') for entry in result.get('items', [])]
    ids = [value for value in ids if re.fullmatch(r'[A-Za-z0-9_-]{11}', value)]
    if not ids:
        return []
    result = get_json(host, '/youtube/v3/videos', deadline, {
        'part': 'snippet,statistics,contentDetails', 'id': ','.join(ids),
    }, headers)
    leads = []
    for video in result.get('items', []):
        video_id = video.get('id')
        if video_id not in ids:
            continue
        snippet = video.get('snippet', {})
        leads.append(dict(platform='youtube', source_url='https://www.youtube.com/watch?v=' + video_id,
                          title=snippet.get('title', ''), author=snippet.get('channelTitle', ''),
                          date=(snippet.get('publishedAt') or '')[:10],
                          description=snippet.get('description') or '', duration=video.get('contentDetails', {}).get('duration'),
                          likes=count(video.get('statistics', {}).get('likeCount')),
                          replies=count(video.get('statistics', {}).get('commentCount'))))
    return leads


def count(value):
    if type(value) is int and value >= 0:
        return value
    return int(value) if isinstance(value, str) and re.fullmatch(r'[0-9]{1,16}', value) else None


def candidate(platform, source_id, url, text, *, date='', author='', **metrics):
    return dict(id=f'{platform}:{source_id}', platform=platform, native_id=source_id, url=url,
                text=text, date=date[:10], author=author, author_name=author,
                likes=count(metrics.get('likes')), replies=count(metrics.get('replies')),
                bookmarks=count(metrics.get('bookmarks')), reposts=count(metrics.get('reposts')),
                views=count(metrics.get('views')))


def peertube_hits(query, deadline):
    result = get_json('sepiasearch.org', '/api/v1/search/videos', deadline, {'search': query, 'count': 25})
    for hit in result.get('data', []):
        url, video_id = hit.get('url', ''), hit.get('uuid', '')
        try:
            host = https_origin(url)
        except ValueError:
            continue
        if host in PEERTUBE_HOSTS and UUID.fullmatch(video_id):
            yield dict(host=host, uuid=video_id, text=caption(hit), date=hit.get('publishedAt') or '',
                       duration=hit.get('duration'))


def caption(video):
    return ' '.join(filter(None, [(video.get('name') or '').strip(), (video.get('description') or '').strip()]))


def peertube_video(hit, deadline, max_height):
    host, video_id = hit['host'], hit['uuid']
    info = get_json(host, '/api/v1/videos/' + video_id, deadline)
    if info.get('downloadEnabled') is not True or info.get('uuid') != video_id:
        return None
    files = (info.get('files') or []) + [
        file for playlist in info.get('streamingPlaylists', []) for file in playlist.get('files', [])
    ]
    eligible = []
    for file in files:
        size = count(file.get('size'))
        height = count(file.get('resolution', {}).get('id'))
        url = file.get('fileDownloadUrl', '')
        try:
            if height and size and size <= MAX_MEDIA_BYTES and https_origin(url) == host:
                eligible.append((height, url))
        except ValueError:
            continue
    if not eligible:
        return None
    bounded = [option for option in eligible if option[0] <= max_height]
    url = (max(bounded) if bounded else min(eligible))[1]
    row = candidate('peertube', video_id, f'https://{host}/videos/watch/{video_id}', caption(info),
                    date=info.get('publishedAt') or '', author=(info.get('account') or {}).get('displayName', ''),
                    likes=info.get('likes'), replies=info.get('comments'), views=info.get('views'))
    row.update(duration=info.get('duration'), download_url=url, download_method='platform_download')
    licence = info.get('licence') or {}
    if licence.get('id') is not None:
        row['source_licence'] = licence.get('label')
    return row


def local_entries(manifest):
    if not manifest:
        return []
    manifest = Path(manifest).expanduser().resolve()
    records = json.loads(manifest.read_text(encoding='utf-8'))
    if not isinstance(records, list):
        raise ValueError('备用素材清单须为 JSON 数组')
    entries = []
    for index, record in enumerate(records, 1):
        try:
            entries.append(local_entry(record, manifest.parent))
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f'备用素材清单第 {index} 条：{exc}') from exc
    return entries


def local_entry(record, directory):
    if not isinstance(record, dict):
        raise ValueError('素材记录须为对象')
    platform = record['platform']
    if platform not in COLLECTION_IMPORTED_PLATFORMS:
        raise ValueError('已取得文件的平台须为 ' + '、'.join(sorted(COLLECTION_IMPORTED_PLATFORMS)))
    url = record['source_url']
    host = https_origin(url)
    parts = urlsplit(url)
    title = record['title'].strip() if isinstance(record['title'], str) else ''
    if not title:
        raise ValueError('必须填写原始素材标题')
    date = record.get('date') or ''
    if date:
        datetime.date.fromisoformat(date)
    media_id = str(record.get('media_id') or '')
    identity = urlunsplit(('https', host, parts.path.rstrip('/'), parts.query if not media_id else '', ''))
    # 社媒跟踪参数和短网址不改变原帖 ID。
    native_formats = {
        'vimeo': ('vimeo.com', r'/(?:video/)?([0-9]+)(?:/[^/]*)?/?$'),
        'youtube_shorts': ('youtube.com', r'/shorts/([A-Za-z0-9_-]{11})/?$'),
        'instagram': ('instagram.com', r'/(?:reel|p)/([A-Za-z0-9_-]+)/?$'),
        'tiktok': ('tiktok.com', r'/@[^/]+/video/([0-9]+)/?$'),
    }
    if platform in native_formats:
        domain, expression = native_formats[platform]
        match = re.search(expression, parts.path) if host == domain or host.endswith('.' + domain) else None
        if not match:
            raise ValueError('必须提供可识别的该平台原帖链接')
        source_id = match.group(1)
    else:
        source_id = hashlib.sha256((identity + '#' + media_id).encode()).hexdigest()[:24]
    local_file = (directory / record['file']).resolve()
    if local_file.suffix.lower() not in LOCAL_SUFFIXES:
        raise ValueError('本地文件须使用受支持的视频扩展名')
    text = ' '.join(filter(None, (title, record.get('description'))))
    row = candidate(platform, source_id, url, text, date=date, author=record.get('author', ''),
                    **{key: record.get(key) for key in ('likes', 'replies', 'bookmarks', 'reposts', 'views')})
    row.update(import_file=str(local_file), download_method='imported_source_file')
    return row


def acquire(row, out, deadline):
    directory = out / 'videos'
    directory.mkdir(parents=True, exist_ok=True)
    original = Path(row['import_file']) if row.get('import_file') else None
    suffix = original.suffix.lower() if original else Path(urlsplit(row['download_url']).path).suffix.lower()
    target = directory / (row['id'].replace(':', '-') + (suffix if suffix in LOCAL_SUFFIXES else '.mp4'))
    if not target.exists():
        partial = target.with_suffix(target.suffix + '.part')
        try:
            if original:
                if not original.is_file() or not 0 < original.stat().st_size <= MAX_MEDIA_BYTES:
                    raise ValueError('本地素材缺失、为空或超过 128 MiB')
                shutil.copyfile(original, partial)
            else:
                with open_public(row['download_url'], deadline) as response, partial.open('wb') as handle:
                    size = 0
                    while chunk := response.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_MEDIA_BYTES or time.monotonic() >= deadline:
                            raise ValueError('下载超过大小或时间限制')
                        handle.write(chunk)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    probe = finder.probe_video(str(target))
    if not probe['width'] or not probe['height'] or not probe['duration']:
        target.unlink(missing_ok=True)
        raise ValueError('备用原件无法解析为视频')
    return {'file': str(target), 'size_bytes': target.stat().st_size, **probe}
