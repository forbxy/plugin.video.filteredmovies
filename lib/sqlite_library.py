from contextlib import closing, contextmanager
from pathlib import Path
import re
from urllib.parse import quote, unquote, unquote_plus

try:
    import sqlite3
except ImportError:
    sqlite3 = None


class SQLiteLibraryError(Exception):
    pass


_TABLES = {
    'movie': ('movie_view', 'idMovie', 'movieid'),
    'tvshow': ('tvshow_view', 'idShow', 'tvshowid'),
    'episode': ('episode_view', 'idEpisode', 'episodeid'),
    'set': ('sets', 'idSet', 'setid'),
}
_LIST_METHODS = {
    'VideoLibrary.GetMovies': ('movie', 'movies'),
    'VideoLibrary.GetTVShows': ('tvshow', 'tvshows'),
    'VideoLibrary.GetEpisodes': ('episode', 'episodes'),
    'VideoLibrary.GetMovieSets': ('set', 'sets'),
}
_TITLE = {'movie': 'v.c00', 'tvshow': 'v.c00', 'episode': 'v.c00', 'set': 'v.strSet'}
_PROGRESS_FIELDS = {
    'dateadded': "COALESCE(v.dateAdded, '')",
    'lastplayed': "COALESCE(v.lastPlayed, '')",
    'playcount': 'COALESCE(v.playCount, 0)',
}
_RATING = 'COALESCE(v.rating, 0.0)'
_SET_STATS_JOIN = '''
    LEFT JOIN (
        SELECT idSet,
               MAX(CAST(premiered AS INTEGER)) AS year,
               AVG(NULLIF(rating, 0)) AS rating,
               MAX(dateAdded) AS dateadded,
               MAX(lastPlayed) AS lastplayed,
               CASE WHEN MIN(COALESCE(playCount, 0)) > 0
                    THEN CAST(AVG(playCount) AS INTEGER) END AS playcount
        FROM movie_view
        WHERE idSet IS NOT NULL AND isDefaultVersion = 1
        GROUP BY idSet
    ) AS stats ON stats.idSet = v.idSet'''
_SET_STATS_FIELDS = {
    'year': 'COALESCE(stats.year, 0)',
    'rating': 'COALESCE(stats.rating, 0.0)',
    'dateadded': "COALESCE(stats.dateadded, '')",
    'lastplayed': "COALESCE(stats.lastplayed, '')",
    'playcount': 'COALESCE(stats.playcount, 0)',
}
_FIELDS = {
    'movie': {
        **_PROGRESS_FIELDS,
        'originaltitle': "COALESCE(v.c16, '')",
        'year': 'CAST(COALESCE(v.premiered, 0) AS INTEGER)',
        'rating': _RATING,
        'runtime': 'CAST(COALESCE(v.c11, 0) AS INTEGER)',
        'setid': 'COALESCE(v.idSet, 0)',
    },
    'tvshow': {
        'dateadded': _PROGRESS_FIELDS['dateadded'],
        'lastplayed': _PROGRESS_FIELDS['lastplayed'],
        'originaltitle': "COALESCE(v.c09, '')",
        'year': 'CAST(COALESCE(v.c05, 0) AS INTEGER)',
        'rating': _RATING,
        'episode': 'COALESCE(v.totalCount, 0)',
        'watchedepisodes': 'COALESCE(v.watchedcount, 0)',
        'playcount': 'CASE WHEN v.totalCount > 0 AND v.watchedcount = v.totalCount THEN 1 ELSE 0 END',
    },
    'episode': {
        'tvshowid': 'v.idShow',
        'season': 'CAST(COALESCE(v.c12, 0) AS INTEGER)',
        'episode': 'CAST(COALESCE(v.c13, 0) AS INTEGER)',
        'runtime': 'CAST(COALESCE(v.c09, 0) AS INTEGER)',
    },
    'set': {
        'plot': "COALESCE(v.strOverview, '')",
        **_SET_STATS_FIELDS,
    },
}
_INDEX_FIELDS = {
    'movie': ('movie', 'idMovie', 'c00', 'c16'),
    'tvshow': ('tvshow', 'idShow', 'c00', 'c09'),
    'set': ('sets', 'idSet', 'strSet', 'strOverview'),
}
_TEXT_OPERATORS = {
    'contains': ('LIKE', '%{}%'),
    'doesnotcontain': ('NOT LIKE', '%{}%'),
    'startswith': ('LIKE', '{}%'),
    'is': ('LIKE', '{}'),
    'isnot': ('NOT LIKE', '{}'),
}
_URL_ESCAPE = re.compile(r'%[0-9A-Fa-f]{2}')
_URL_SCHEME = re.compile(r'^[a-z][a-z0-9+.-]*://', re.IGNORECASE)
_HTTP_STYLE_OPTION_SCHEMES = {'http', 'https', 'dav', 'davs', 'shout', 'shouts', 'plugin', 'rtsp'}
_PIPE_OPTION_SCHEMES = _HTTP_STYLE_OPTION_SCHEMES | {'ftp', 'ftps', 'nfs'}


def _filter_sql(rule, media):
    for group, operator in (('and', ' AND '), ('or', ' OR ')):
        if group in rule:
            conditions, values = [], []
            for child in rule[group]:
                condition, arguments = _filter_sql(child, media)
                conditions.append(condition)
                values.extend(arguments)
            return '(' + operator.join(conditions) + ')', values

    field, operator, value = rule['field'], rule['operator'], rule['value']
    if field == 'inprogress' and media == 'episode' and operator == 'true':
        return 'v.idFile IN (SELECT idFile FROM bookmark WHERE type = 1)', []
    if field in ('genre', 'country', 'tag'):
        _, column, _ = _TABLES[media]
        _, pattern = _TEXT_OPERATORS[operator]
        exists = 'NOT EXISTS' if operator in ('doesnotcontain', 'isnot') else 'EXISTS'
        return (
            f'{exists} (SELECT 1 FROM {field}_link link '
            f'JOIN {field} target ON target.{field}_id = link.{field}_id '
            f'WHERE link.media_id = v.{column} AND link.media_type = ? AND target.name LIKE ?)',
            [media, pattern.format(value)],
        )

    if field == 'title':
        expression = f"COALESCE({_TITLE[media]}, '')"
    elif field == 'set' and media == 'movie':
        expression = "COALESCE(v.strSet, '')"
    else:
        expression = _FIELDS[media][field]

    if field in ('year', 'rating'):
        if operator == 'between':
            return f'{expression} BETWEEN ? AND ?', [float(bound) for bound in value]
        comparison = {'is': '=', 'lessthan': '<'}[operator]
        return f'{expression} {comparison} ?', [float(value)]
    comparison, pattern = _TEXT_OPERATORS[operator]
    return f'{expression} {comparison} ?', [pattern.format(value)]


def _order_sql(media, sort):
    method = sort.get('method', 'none')
    id_column = _TABLES[media][1]
    if method == 'none':
        return f'v.{id_column}'
    if method == 'random':
        return 'RANDOM()'
    direction = 'DESC' if sort.get('order') == 'descending' else 'ASC'
    expression = _FIELDS[media].get(method)
    if expression is None:
        # 合集的排序会在调用方补完评分和播放进度后执行。
        return f'v.{id_column}'
    if method == 'dateadded':
        return f'{expression} {direction}, v.{id_column} {direction}'
    return f'{expression} {direction}, {_TITLE[media]} COLLATE NOCASE {direction}'


def _media_file(folder, filename):
    if not filename or not folder or _URL_SCHEME.match(filename):
        return filename or folder

    protocol_options = {}
    scheme = folder.partition('://')[0].lower() if '|' in folder else ''
    if scheme in _PIPE_OPTION_SCHEMES:
        folder, _, folder_options = folder.partition('|')
        filename, _, file_options = filename.partition('|')

        # Kodi 先拼接目录和文件名，再附上 URL 参数和协议选项。
        option_pattern = r'[?;#]' if scheme in _HTTP_STYLE_OPTION_SCHEMES else r'\?'
        url_options = re.search(option_pattern, folder)
        if url_options:
            option_start = url_options.start()
            if not re.search(option_pattern, filename):
                filename += folder[option_start:]
            folder = folder[:option_start]

        # 同名协议选项以文件的值为准，保留选项原有的编码。
        for option in (folder_options + '&' + file_options).split('&'):
            key = unquote_plus(option.partition('=')[0])
            if key:
                protocol_options[key] = option

    separator = '\\' if '\\' in folder and '/' not in folder else '/'
    path = folder.rstrip('/\\') + separator + filename
    if protocol_options:
        path += '|' + '&'.join(protocol_options.values())
    return path


def _art_url(url, schema):
    kind = options = ''
    if url.lower().startswith('image://'):
        if schema == 131:
            return url
        # Kodi 22 重新生成 image:// URL，去掉末尾用于显示的文件名。
        source, separator, query = url[8:].partition('?')
        authority = source.split('/', 1)[0]
        kind, at, path = authority.rpartition('@')
        kind += at
        options = separator + query
        url = unquote(path)
    encoded = quote(url, safe='-._!()').replace('~', '%7e')
    encoded = _URL_ESCAPE.sub(lambda escape: escape.group().lower(), encoded)
    return f'image://{kind}{encoded}/{options}'


def _add_art(db, media, items, id_key, schema):
    for start in range(0, len(items), 500):
        batch = items[start:start + 500]
        art = {item[id_key]: item.setdefault('art', {}) for item in batch}
        placeholders = ','.join('?' for _ in art)
        rows = db.execute(
            'SELECT media_id, type, url FROM art WHERE media_type = ? '
            f"AND media_id IN ({placeholders}) AND type IN ('poster', 'thumb', 'fanart')",
            (media, *art),
        )
        for media_id, art_type, url in rows:
            if url:
                art[media_id][art_type] = _art_url(url, schema)


def _select_items(db, media, params, schema):
    table, id_column, id_key = _TABLES[media]
    props = params.get('properties', [])
    sort = params.get('sort', {})
    source = f'{table} v'
    columns = [f'v.{id_column} AS {id_key}', f"COALESCE({_TITLE[media]}, '') AS label"]
    columns.extend(f'{_FIELDS[media][prop]} AS {prop}' for prop in props if prop in _FIELDS[media])
    if 'file' in props:
        columns.append("COALESCE(v.strPath, '') AS folder")
        if media != 'tvshow':
            columns.append("COALESCE(v.strFileName, '') AS filename")
    if 'resume' in props:
        columns.extend(('CAST(COALESCE(v.resumeTimeInSeconds, 0) AS INTEGER) AS position',
                        'CAST(COALESCE(v.totalTimeInSeconds, 0) AS INTEGER) AS total'))

    where, values = [], []
    if media == 'movie':
        where.append('v.isDefaultVersion = 1')
    if media == 'set':
        where.append('v.idSet IN (SELECT idSet FROM movie WHERE idSet IS NOT NULL)')
        # T9 建索引只读标题和介绍，可以跳过合集统计。
        if params.get('filter') or _SET_STATS_FIELDS.keys() & {*props, sort.get('method')}:
            source += _SET_STATS_JOIN
    if 'movieid' in params:
        where.append('v.idMovie = ?')
        values.append(params['movieid'])
    if 'tvshowid' in params:
        where.append('v.idShow = ?')
        values.append(params['tvshowid'])
    if params.get('season', -1) >= 0:
        where.append('CAST(v.c12 AS INTEGER) = ?')
        values.append(params['season'])
    if params.get('filter'):
        condition, arguments = _filter_sql(params['filter'], media)
        where.append(condition)
        values.extend(arguments)

    sql = f"SELECT {', '.join(columns)} FROM {source}"
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY ' + _order_sql(media, sort)
    limits = params.get('limits', {})
    start, end = limits.get('start', 0), limits.get('end', 0)
    sql += ' LIMIT ? OFFSET ?'
    values.extend((max(0, end - start) if end else -1, start))

    items = [dict(row) for row in db.execute(sql, values)]
    for item in items:
        if 'title' in props:
            item['title'] = item['label']
        if 'file' in props:
            item['file'] = _media_file(item.pop('folder'), item.pop('filename', ''))
        if 'resume' in props:
            item['resume'] = {'position': item.pop('position'), 'total': item.pop('total')}
    if 'art' in props:
        _add_art(db, media, items, id_key, schema)
    return items


def _read_request(db, request, schema):
    method = request['method']
    params = request.get('params', {})
    if method == 'VideoLibrary.GetMovieDetails':
        items = _select_items(db, 'movie', params, schema)
        return {'moviedetails': items[0]} if items else {}
    if method not in _LIST_METHODS:
        raise SQLiteLibraryError(f'Unsupported library request: {method}')
    media, key = _LIST_METHODS[method]
    return {key: _select_items(db, media, params, schema)}


class SQLiteLibrary:
    def __init__(self, path, schema):
        if sqlite3 is None:
            raise SQLiteLibraryError('Kodi Python has no sqlite3 module')
        self.path = Path(path)
        self.schema = schema

    @contextmanager
    def _transaction(self, write=False):
        mode = 'rw' if write else 'ro'
        try:
            with closing(sqlite3.connect(f'{self.path.as_uri()}?mode={mode}', uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                    row = db.execute('SELECT idVersion FROM version LIMIT 1').fetchone()
                    actual = row[0] if row else None
                    if actual != self.schema:
                        raise SQLiteLibraryError(f'Expected video database version {self.schema}, found {actual}')
                    yield db
        except sqlite3.Error as error:
            raise SQLiteLibraryError(str(error)) from error

    def read(self, payload):
        with self._transaction() as db:
            if isinstance(payload, list):
                return [{'jsonrpc': '2.0', 'id': request['id'], 'result': _read_request(db, request, self.schema)}
                        for request in payload]
            return _read_request(db, payload, self.schema)

    def write_index(self, media, updates):
        table, id_column, title_column, field = _INDEX_FIELDS[media]
        # 只更新查询时看到的版本，避免覆盖随后由 Kodi 或同步插件写入的标题/索引。
        sql = (f'UPDATE {table} SET {field} = ? WHERE {id_column} = ? AND {title_column} = ? '
               f"AND COALESCE({field}, '') = ?")
        with self._transaction(write=True) as db:
            cursor = db.executemany(sql, ((item['value'], item['id'], item['title'], item['previous'])
                                         for item in updates))
            return cursor.rowcount
