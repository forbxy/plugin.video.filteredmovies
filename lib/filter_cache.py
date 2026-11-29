import json
from pathlib import Path
import re
import threading
import time

import xbmc
import xbmcvfs

from . import video_library
from .common import log


_CACHE_DIR = Path(xbmcvfs.translatePath('special://temp/')) / 'filteredmovies-prefetch'
_REQUEST_ID = re.compile(r'first_[0-9a-f]{32}')
_WAIT_SECONDS = 1.0


def _remove(path):
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        log(f'Unable to remove filter prefetch file: {error}', xbmc.LOGWARNING)


def discard(reload_id):
    prefix = _CACHE_DIR / reload_id
    _remove(prefix.with_suffix('.pending'))
    _remove(prefix.with_suffix('.json'))


def _prefetch(reload_id, query, access):
    prefix = _CACHE_DIR / reload_id
    pending = prefix.with_suffix('.pending')
    ready = prefix.with_suffix('.json')
    temporary = prefix.with_suffix('.tmp')
    try:
        items = video_library.get_items(access, **query)
        if pending.is_file():
            with temporary.open('w', encoding='utf-8') as stream:
                json.dump({'query': query, 'access': access.cache_key, 'items': items},
                          stream, ensure_ascii=False)
            temporary.replace(ready)
    except Exception as error:
        log(f'Unable to prefetch filter results: {error}', xbmc.LOGWARNING)
        discard(reload_id)
    finally:
        _remove(temporary)
        if not pending.is_file():
            _remove(ready)


def start(reload_id, query, access):
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (_CACHE_DIR / reload_id).with_suffix('.pending').touch(exist_ok=False)
        threading.Thread(target=_prefetch, args=(reload_id, query, access), daemon=True).start()
    except (OSError, RuntimeError) as error:
        log(f'Unable to start filter prefetch: {error}', xbmc.LOGWARNING)
        discard(reload_id)


def take(reload_id, query, cache_key):
    # reload_id 来自插件 URL。只有首屏生成的请求 ID 可以访问预取文件。
    if not _REQUEST_ID.fullmatch(reload_id):
        return None

    prefix = _CACHE_DIR / reload_id
    pending = prefix.with_suffix('.pending')
    ready = prefix.with_suffix('.json')
    deadline = time.monotonic() + _WAIT_SECONDS
    try:
        while pending.is_file():
            try:
                with ready.open(encoding='utf-8') as stream:
                    payload = json.load(stream)
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    break
                xbmc.sleep(50)
                continue

            # 删除标记即领取消费权。超时、关闭或另一消费者都可以先使标记失效。
            pending.unlink()
            if (isinstance(payload, dict) and payload.get('query') == query
                    and payload.get('access') == cache_key):
                items = payload.get('items')
                if isinstance(items, list):
                    return items
            break
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as error:
        log(f'Unable to read filter prefetch: {error}', xbmc.LOGWARNING)
    finally:
        discard(reload_id)
    return None
