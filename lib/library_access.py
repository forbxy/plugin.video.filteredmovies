import json
from pathlib import Path
import re
import time
from xml.etree import ElementTree

import xbmc
import xbmcgui
import xbmcvfs

from .common import ADDON_ID, get_addon, get_setting, jsonrpc_request, log, notification
from .sqlite_library import SQLiteLibrary, SQLiteLibraryError


_VIDEO_SCHEMA = {21: 131, 22: 150}


def _report(label, detail):
    home = xbmcgui.Window(10000)
    signature = f'{label}:{detail}'
    last_time, _, last_signature = home.getProperty('MFG.SQLiteWarning').partition('|')
    now = time.monotonic()
    if last_signature == signature and now - float(last_time) < 12:
        return
    home.setProperty('MFG.SQLiteWarning', f'{now}|{signature}')
    log(f'SQLite video library: {detail}', xbmc.LOGWARNING)
    notification(get_addon().getLocalizedString(label), duration=5000)


def _advanced_video_database():
    system = 'special://xbmc/system/advancedsettings.xml'
    profile = 'special://profile/advancedsettings.xml'
    if not xbmcvfs.exists(profile):
        profile = 'special://masterprofile/advancedsettings.xml'

    config = {}
    for location in (system, profile):
        if xbmcvfs.exists(location):
            root = ElementTree.parse(xbmcvfs.translatePath(location)).getroot()
            if root.tag.lower() != 'advancedsettings':
                raise SQLiteLibraryError(f'Invalid root in {location}')
            database = root.find('videodatabase')
            if database is not None:
                for key in ('type', 'host', 'name'):
                    value = database.findtext(key)
                    if value is not None:
                        config[key] = value.strip()
    return config


def _active_database_name(prefix):
    build = xbmc.getInfoLabel('System.BuildVersion')
    release = re.match(r'\d+', build)
    major = int(release.group()) if release else None
    if major not in _VIDEO_SCHEMA:
        raise SQLiteLibraryError(f'Unsupported Kodi version for direct SQLite: {build}')

    if major == 22:
        # Kodi 22 可以报告正在使用的数据库名。开发版的数据库版本可能不同于 RC2。
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'Database.GetDatabaseName',
                   'params': {'type': 'videos'}}
        result = json.loads(xbmc.executeJSONRPC(json.dumps(payload))).get('result')
        if isinstance(result, str):
            match = re.fullmatch(re.escape(prefix) + r'(\d+)(?:\.db)?', result)
            if match:
                schema = int(match[1])
                return f'{prefix}{schema}.db', schema

    schema = _VIDEO_SCHEMA[major]
    return f'{prefix}{schema}.db', schema


def _sqlite_database(config):
    name, schema = _active_database_name(config.get('name') or 'MyVideos')
    location = config.get('host') or 'special://database/'
    translated = xbmcvfs.translatePath(location)
    path = Path(translated).expanduser()
    if '://' in translated or not path.is_absolute():
        raise SQLiteLibraryError('SQLite database must be on a local filesystem with an absolute path')
    path = path / name.lstrip('/\\')
    if not path.is_file():
        raise SQLiteLibraryError(f'Video database file not found: {path}')
    return SQLiteLibrary(path.resolve(), schema)


class LibraryAccess:
    def __init__(self, mode, sqlite=None):
        self.mode = mode
        self.sqlite = sqlite

    @property
    def available(self):
        return self.mode == 'jsonrpc' or self.sqlite is not None

    @property
    def cache_key(self):
        return [self.mode, str(self.sqlite.path)] if self.sqlite else [self.mode]

    def read(self, payload):
        if self.mode == 'jsonrpc':
            return jsonrpc_request(payload)
        if self.sqlite:
            try:
                return self.sqlite.read(payload)
            except SQLiteLibraryError as error:
                _report(32045, str(error))
        return None

    def write_index(self, media, updates):
        try:
            return self.sqlite.write_index(media, updates)
        except SQLiteLibraryError as error:
            _report(32045, str(error))
            raise


def get_access(addon_id=ADDON_ID):
    if get_setting('video_library_access', addon_id) == 'jsonrpc':
        return LibraryAccess('jsonrpc')

    try:
        config = _advanced_video_database()
        database_type = config.get('type', '').lower()
        if database_type not in ('', 'sqlite', 'sqlite3'):
            _report(32043, f'Unsupported video database type in advancedsettings.xml: {database_type}')
            return LibraryAccess('sqlite')
        return LibraryAccess('sqlite', _sqlite_database(config))
    except (SQLiteLibraryError, ElementTree.ParseError, OSError, ValueError) as error:
        _report(32044, str(error))
        return LibraryAccess('sqlite')
