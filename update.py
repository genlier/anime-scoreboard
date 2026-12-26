"""Build the public dataset from Bangumi official Archive and MyAnimeList API v2."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit
import zipfile


ROOT = Path(__file__).resolve().parent
BANGUMI_ARCHIVE_LATEST = 'https://raw.githubusercontent.com/bangumi/Archive/master/aux/latest.json'
MAL = 'https://api.myanimelist.net/v2'
JIKAN = 'https://api.jikan.moe/v4'
MAPPING = 'https://rhilip.github.io/BangumiExtLinker/data/anime_map.json'
POOL_SIZE = 40_000
MAL_FIELDS = 'mean,num_scoring_users,alternative_titles,start_date,media_type,num_episodes,status,nsfw,genres'
MAL_CONTENT_GENRES = ('ecchi', 'erotica', 'hentai')


class ApiStatusError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, client_id):
        self.client_id = client_id
        self.last_request = {}

    def get(self, url, *, missing_ok=False, redirect_budget=2, min_delay=None, retries=0):
        host = urlsplit(url).hostname
        options = ['header = "Accept: application/json"',
                   'user-agent = "genlier/anime-scoreboard (https://github.com/genlier/anime-scoreboard)"']
        if host == 'api.myanimelist.net':
            options.append('header = ' + json.dumps('X-MAL-CLIENT-ID: ' + self.client_id))
        delay = min_delay if min_delay is not None else (1.05 if host == 'api.jikan.moe' else 0.5)
        time.sleep(max(0, self.last_request.get(host, 0) + delay - time.monotonic()))
        self.last_request[host] = time.monotonic()
        # The client ID goes over stdin, so it stays out of process listings and command logs.
        curl = 'curl.exe' if os.name == 'nt' else 'curl'
        try:
            response = subprocess.run(
                [curl, '-q', '--noproxy', '*', '--proto', '=https', '--silent', '--show-error', '--fail',
                 '--connect-timeout', '10', '--max-time', '25',
                 '--config', '-', '--write-out', '\n%{http_code}\n%{redirect_url}', '--url', url],
                input=('\n'.join(options) + '\n').encode(), capture_output=True, timeout=40,
            )
        except subprocess.TimeoutExpired:
            if retries < 3:
                time.sleep(2 * (retries + 1))
                return self.get(url, missing_ok=missing_ok, redirect_budget=redirect_budget,
                                min_delay=min_delay, retries=retries + 1)
            raise RuntimeError(f'Could not complete a direct curl request to {host}: TimeoutExpired') from None
        except FileNotFoundError as error:
            raise RuntimeError(f'Could not complete a direct curl request to {host}: {error.__class__.__name__}') from None
        rest, _, redirect = response.stdout.rpartition(b'\n')
        body, _, status = rest.rpartition(b'\n')
        if (status == b'429' or status.startswith(b'5') or (response.returncode in (18, 28, 35, 52, 56) and status in (b'', b'000', b'200'))) and retries < 3:
            time.sleep(2 * (retries + 1))
            return self.get(url, missing_ok=missing_ok, redirect_budget=redirect_budget,
                            min_delay=min_delay, retries=retries + 1)
        if status == b'404' and missing_ok:
            return None
        if status in (b'301', b'302', b'303', b'307', b'308'):
            target = urlsplit(redirect.decode(errors='replace'))
            original = urlsplit(url)
            same_origin = target.scheme == 'https' and target.netloc == original.netloc
            same_ranking_page = (original.path.rstrip('/') == target.path.rstrip('/') == '/v2/anime/ranking')
            detail_redirect = bool(missing_ok and re.fullmatch(r'/v2/anime/\d+/?', target.path))
            if redirect_budget and same_origin and (same_ranking_page or detail_redirect):
                return self.get(target.geturl(), missing_ok=missing_ok, redirect_budget=redirect_budget - 1,
                                min_delay=min_delay)
            if missing_ok:
                return None
            destination = target.hostname or 'no host in Location'
            raise ApiStatusError(status, f'{host} sent HTTP {status.decode()} redirect to {destination}.')
        if status in (b'401', b'403') and host == 'api.myanimelist.net':
            raise RuntimeError(f'MyAnimeList HTTP {status.decode()}. Check the API application and MAL_CLIENT_ID.')
        if response.returncode and status in (b'', b'000', b'200'):
            raise RuntimeError(f'Direct curl request to {host} failed (curl code {response.returncode}).')
        if status != b'200':
            raise ApiStatusError(status, f'{host} did not return HTTP 200 (status {status.decode(errors="replace")}).')
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            if retries < 3:
                time.sleep(2 * (retries + 1))
                return self.get(url, missing_ok=missing_ok, redirect_budget=redirect_budget,
                                min_delay=min_delay, retries=retries + 1)
            raise


def parse_archive_eps(infobox):
    if not infobox:
        return None
    match = re.search(r'\|\s*话数\s*=\s*(\d+)', str(infobox))
    return int(match.group(1)) if match else None


def parse_archive_aliases(infobox):
    if not infobox:
        return []
    text = str(infobox)
    aliases = []
    block = re.search(r'\|\s*别名\s*=\s*\{([^}]*)\}', text)
    if block:
        for item in re.findall(r'\[([^\[\]\r\n]+)\]', block.group(1)):
            value = item.split('|', 1)[-1].strip()
            if value:
                aliases.append(value)
    else:
        single = re.search(r'\|\s*别名\s*=\s*([^\r\n|{}]+)', text)
        if single:
            value = single.group(1).strip()
            if value:
                aliases.append(value)
    return list(dict.fromkeys(aliases))


def normalize_archive_subject(raw):
    details = raw.get('score_details') or {}
    total = sum(int(v) for v in details.values() if isinstance(v, (int, float)) or str(v).isdecimal())
    infobox = raw.get('infobox')
    return {
        'id': raw['id'],
        'name': raw.get('name') or '',
        'name_cn': raw.get('name_cn') or '',
        'aliases': parse_archive_aliases(infobox),
        'platform': str(raw.get('platform') or '').strip(),
        'date': raw.get('date') or '',
        'eps': parse_archive_eps(infobox),
        'nsfw': bool(raw['nsfw']) if raw.get('nsfw') is not None else None,
        'rating': {
            'score': raw.get('score'),
            'total': total,
            'rank': raw.get('rank') or 0,
        },
    }


def load_bangumi_archive(api, *, include_episodes=True):
    meta = api.get(BANGUMI_ARCHIVE_LATEST, min_delay=0)
    url = meta.get('browser_download_url') or ''
    if not url.startswith('https://github.com/bangumi/Archive/'):
        raise RuntimeError(f'Unexpected Bangumi archive URL: {url}')
    print(f'Downloading Bangumi official archive: {meta.get("name")} ({meta.get("size", 0) // (1024 * 1024)} MB)...', flush=True)
    curl = 'curl.exe' if os.name == 'nt' else 'curl'
    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = Path(tmpdir) / 'archive.zip'
        proc = subprocess.run(
            [curl, '-q', '--noproxy', '*', '--proto', '=https', '--silent', '--show-error', '--fail',
             '--location', '--connect-timeout', '15', '--max-time', '180',
             '-o', str(zip_path), url],
            capture_output=True, timeout=200,
        )
        if proc.returncode != 0:
            raise RuntimeError(f'Failed to download Bangumi archive (curl {proc.returncode}): '
                               f'{proc.stderr.decode(errors="replace").strip()}')
        all_anime = {}
        rated_ids = set()
        nsfw_count = 0
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            subject_member = next((name for name in names if name.endswith('subject.jsonlines')), None)
            if not subject_member:
                raise RuntimeError('Bangumi archive did not contain subject.jsonlines.')
            with zf.open(subject_member) as stream:
                for raw_line in stream:
                    if not raw_line.strip():
                        continue
                    row = json.loads(raw_line)
                    if row.get('type') != 2:
                        continue
                    norm = normalize_archive_subject(row)
                    all_anime[norm['id']] = norm
                    if score_value(norm['rating']['score']) is not None and norm['rating']['total'] > 0:
                        rated_ids.add(norm['id'])
                        if norm['nsfw']:
                            nsfw_count += 1

            episode_member = next((name for name in names if name.endswith('episode.jsonlines')), None)
            if include_episodes and episode_member:
                main_counts = Counter()
                sp_counts = Counter()
                with zf.open(episode_member) as stream:
                    for raw_line in stream:
                        if not raw_line.strip():
                            continue
                        ep = json.loads(raw_line)
                        sid = ep.get('subject_id')
                        if sid not in all_anime:
                            continue
                        ep_type = ep.get('type')
                        if ep_type == 0:
                            main_counts[sid] += 1
                        elif ep_type == 1:
                            sp_counts[sid] += 1
                for sid, count in main_counts.items():
                    all_anime[sid]['main_eps'] = count
                for sid, count in sp_counts.items():
                    all_anime[sid]['sp_eps'] = count
                print(f'Episode table loaded: {len(main_counts)} anime with main eps, '
                      f'{len(sp_counts)} with SP/side-story eps.', flush=True)
        print(f'Bangumi archive loaded: {len(all_anime)} total anime, {len(rated_ids)} with valid ratings '
              f'(including {nsfw_count} R18/NSFW).', flush=True)
        return all_anime, rated_ids


def mal_ranking_page(api, offset, size, include_nsfw=True, ranking_type='all', fields=MAL_FIELDS):
    params = {'ranking_type': ranking_type, 'limit': size, 'offset': offset, 'fields': fields}
    if include_nsfw:
        params['nsfw'] = 'true'
    query = urlencode(params)
    return api.get(f'{MAL}/anime/ranking?{query}')['data']


def ranked_mal_by_type(api, ranking_type, limit_total=POOL_SIZE, include_nsfw=True, fields=MAL_FIELDS):
    mal = {}
    page_size = min(500, limit_total)
    offset = 0
    while offset < limit_total:
        size = min(page_size, limit_total - offset)
        try:
            page = mal_ranking_page(api, offset, size, include_nsfw=include_nsfw, ranking_type=ranking_type,
                                    fields=fields)
        except ApiStatusError as error:
            if error.status == b'400' and page_size > 100:
                page_size = 100
                continue
            if error.status in (b'400', b'404', b'307', b'302') and offset > 0:
                # Reached end of ranking list or trailing redirect.
                break
            raise RuntimeError(f'MyAnimeList {ranking_type} offset {offset}: {error}') from None
        if not page:
            break
        for result in page:
            row = result['node']
            mal[row['id']] = row
        offset += len(page)
        if len(page) < size:
            break
    print(f'MyAnimeList ({ranking_type}, nsfw={include_nsfw}): fetched {len(mal)} entries.', flush=True)
    return mal


def mal_content_genres(row):
    genres = row.get('genres')
    if not isinstance(genres, list):
        return None
    names = {str(genre.get('name', '')).strip().casefold() for genre in genres if isinstance(genre, dict)}
    return [name for name in MAL_CONTENT_GENRES if name in names]


def normalize_jikan(payload):
    row = (payload or {}).get('data') or {}
    mal_id = row.get('mal_id')
    if not isinstance(mal_id, int):
        return None
    aired_from = str((row.get('aired') or {}).get('from') or '')[:10]
    status_map = {
        'Finished Airing': 'finished_airing',
        'Currently Airing': 'currently_airing',
        'Not yet aired': 'not_yet_aired',
    }
    type_map = {
        'TV': 'tv',
        'Movie': 'movie',
        'OVA': 'ova',
        'ONA': 'ona',
        'Special': 'special',
        'TV Special': 'tv_special',
        'Music': 'music',
    }
    return {
        'id': mal_id,
        'title': row.get('title') or '',
        'mean': row.get('score'),
        'num_scoring_users': row.get('scored_by'),
        'alternative_titles': {
            'en': row.get('title_english') or '',
            'ja': row.get('title_japanese') or '',
            'synonyms': row.get('title_synonyms') or [],
        },
        'start_date': aired_from,
        'media_type': type_map.get(row.get('type') or '', 'unknown'),
        'num_episodes': row.get('episodes'),
        'status': status_map.get(row.get('status') or '', 'unknown'),
        'genres': (row['genres'] + row['explicit_genres']
                   if isinstance(row.get('genres'), list) and isinstance(row.get('explicit_genres'), list) else None),
    }


def fetch_mal_item(api, item_id, *, allow_jikan=True):
    query = urlencode({'fields': MAL_FIELDS, 'nsfw': 'true'})
    try:
        row = api.get(f'{MAL}/anime/{item_id}?{query}', missing_ok=True)
    except ApiStatusError as error:
        if error.status == b'400':
            fallback_query = urlencode({'fields': MAL_FIELDS})
            row = api.get(f'{MAL}/anime/{item_id}?{fallback_query}', missing_ok=True)
        else:
            raise
    if row and row.get('id') == item_id:
        return row, 'mal'
    if not allow_jikan:
        return None, 'mal'
    try:
        jikan_payload = api.get(f'{JIKAN}/anime/{item_id}', missing_ok=True)
        normalized = normalize_jikan(jikan_payload)
        if normalized and normalized.get('id') == item_id:
            return normalized, 'jikan'
    except (RuntimeError, ValueError, KeyError, TypeError):
        pass
    return None, 'mal'


def resolve_mapping_pairs(rows, bangumi_all, mal):
    """Return 1-to-1 mapped pairs, cleanly disambiguating duplicate mal_id conflicts via date/episode/title checks."""
    raw_pairs = set()
    for row in rows:
        left, right = str(row.get('bgm_id', '')), str(row.get('mal_id', ''))
        if left.isascii() and left.isdecimal() and right.isascii() and right.isdecimal():
            raw_pairs.add((int(left), int(right)))

    by_bgm = defaultdict(set)
    by_mal = defaultdict(set)
    for left, right in raw_pairs:
        by_bgm[left].add(right)
        by_mal[right].add(left)

    resolved = []
    used_bgm = set()
    used_mal = set()
    rescued = 0

    # 1. Clean 1-to-1 pairs first.
    for left, right in sorted(raw_pairs):
        if len(by_bgm[left]) == 1 and len(by_mal[right]) == 1:
            resolved.append((left, right))
            used_bgm.add(left)
            used_mal.add(right)

    # 2. Disambiguate duplicate mal_id groups (e.g. Hunter x Hunter 1999 vs Russian short, One Piece 1999 vs 2027 remake).
    for mal_id, bgm_ids in sorted(by_mal.items()):
        if mal_id in used_mal or len(bgm_ids) <= 1:
            continue
        mal_row = mal.get(mal_id)
        if not mal_row:
            continue
        valid = []
        for bgm_id in sorted(bgm_ids):
            if bgm_id in used_bgm or len(by_bgm[bgm_id]) != 1:
                continue
            bgm_row = bangumi_all.get(bgm_id)
            if combine(bgm_row, mal_row) is not None:
                valid.append(bgm_id)
        winner = None
        if len(valid) == 1:
            winner = valid[0]
        elif len(valid) > 1:
            mal_date = mal_row.get('start_date') or ''
            exact_date = [bid for bid in valid if mal_date and (bangumi_all[bid].get('date') or '') == mal_date]
            if len(exact_date) == 1:
                winner = exact_date[0]
            else:
                alt = mal_row.get('alternative_titles') or {}
                mal_keys = {normalize_title_key(alt.get('ja')), normalize_title_key(mal_row.get('title'))} - {''}
                exact_title = [bid for bid in valid if normalize_title_key(bangumi_all[bid].get('name')) in mal_keys]
                if len(exact_title) == 1:
                    winner = exact_title[0]
                else:
                    ranked_by_votes = sorted(valid, key=lambda bid: (bangumi_all[bid].get('rating') or {}).get('total', 0), reverse=True)
                    top_votes = (bangumi_all[ranked_by_votes[0]].get('rating') or {}).get('total', 0)
                    second_votes = (bangumi_all[ranked_by_votes[1]].get('rating') or {}).get('total', 0)
                    if top_votes >= 100 and top_votes >= second_votes * 10:
                        winner = ranked_by_votes[0]
        if winner is not None:
            resolved.append((winner, mal_id))
            used_bgm.add(winner)
            used_mal.add(mal_id)
            rescued += 1

    return resolved, rescued


def normalize_title_key(value):
    if not value:
        return ''
    text = unicodedata.normalize('NFKC', str(value)).replace('×', 'x').casefold()
    cleaned = ''.join(ch for ch in text if ch.isalnum())
    return cleaned if len(cleaned) >= 3 and not cleaned.isdecimal() else ''


def strip_generic_suffix(key):
    for suffix in ('theanimation', 'animation', 'ova', 'oad', 'ona', 'special', 'movie'):
        if key.endswith(suffix) and len(key) > len(suffix) + 3:
            key = key[:-len(suffix)]
    return key


def bgm_platform_to_mal_type(platform):
    p = str(platform or '').strip().lower()
    if p == 'tv':
        return 'tv'
    if p == 'ova':
        return 'ova'
    if p in ('web', 'ona'):
        return 'ona'
    if p in ('剧场版', 'movie'):
        return 'movie'
    return ''


def pick_unique_mal_for_bgm(bgm_row, mal_ids, mal):
    """When one Bangumi anime collides with multiple same-title MAL entries (e.g., OVA vs DVD bonus Special),
    prefer exact platform/media_type match and non-special main work."""
    if len(mal_ids) == 1:
        return mal_ids[0]
    expected_type = bgm_platform_to_mal_type(bgm_row.get('platform'))
    if expected_type:
        same_type = [mid for mid in mal_ids if (mal[mid].get('media_type') or '') == expected_type]
        if len(same_type) == 1:
            return same_type[0]
    non_special = [mid for mid in mal_ids if (mal[mid].get('media_type') or '') not in ('special', 'tv_special', 'music', 'cm', 'pv')]
    if len(non_special) == 1:
        return non_special[0]
    pool = non_special or mal_ids
    ranked = sorted(pool, key=lambda mid: mal[mid].get('num_scoring_users') or 0, reverse=True)
    top_votes = mal[ranked[0]].get('num_scoring_users') or 0
    second_votes = mal[ranked[1]].get('num_scoring_users') or 0
    if top_votes >= 500 and top_votes >= second_votes * 4:
        return ranked[0]
    return None


def commit_valid_pairs(valid, bangumi_all, mal, used_bgm, used_mal, extra_pairs):
    if not valid:
        return
    by_left = defaultdict(list)
    right_counts = Counter(right for _, right in valid)
    for left, right in valid:
        by_left[left].append(right)
    # 1. Strictly 1-to-1 pairs first.
    for left, rights in by_left.items():
        if len(rights) == 1 and right_counts[rights[0]] == 1 and left not in used_bgm and rights[0] not in used_mal:
            extra_pairs.append((left, rights[0]))
            used_bgm.add(left)
            used_mal.add(rights[0])
    # 2. Disambiguate 1-Bangumi-to-many-MAL collisions (e.g., OVA vs DVD bonus Special sharing same Japanese title).
    for left, rights in by_left.items():
        if left in used_bgm or len(rights) <= 1:
            continue
        available_rights = [r for r in rights if r not in used_mal and right_counts[r] == 1]
        if not available_rights:
            continue
        winner = pick_unique_mal_for_bgm(bangumi_all[left], available_rights, mal)
        if winner is not None:
            extra_pairs.append((left, winner))
            used_bgm.add(left)
            used_mal.add(winner)
def cjk_overlap_stats(a, b):
    a_cjk = ''.join(ch for ch in a if '\u3040' <= ch <= '\u30ff' or '\u4e00' <= ch <= '\u9fff')
    b_cjk = ''.join(ch for ch in b if '\u3040' <= ch <= '\u30ff' or '\u4e00' <= ch <= '\u9fff')
    if len(a_cjk) < 5 or len(b_cjk) < 5:
        return 0, 0.0
    size = SequenceMatcher(None, a_cjk, b_cjk).find_longest_match(0, len(a_cjk), 0, len(b_cjk)).size
    return size, size / min(len(a_cjk), len(b_cjk))


def match_unmapped_by_title(bangumi_all, rated_bgm_ids, mal, existing_pairs):
    """Strict 1-to-1 secondary matcher using all Bangumi/MAL aliases plus shared-date/CJK-substring fallback."""
    used_bgm = {left for left, _ in existing_pairs}
    used_mal = {right for _, right in existing_pairs}

    bgm_by_title = defaultdict(list)
    for bgm_id in rated_bgm_ids:
        if bgm_id in used_bgm:
            continue
        row = bangumi_all[bgm_id]
        keys = {normalize_title_key(row.get('name'))}
        for alias in row.get('aliases') or []:
            keys.add(normalize_title_key(alias))
        keys.discard('')
        for key in keys:
            bgm_by_title[key].append(bgm_id)

    mal_by_title = defaultdict(list)
    for mal_id, row in mal.items():
        if mal_id in used_mal:
            continue
        if score_value(row.get('mean')) is None or not row.get('num_scoring_users'):
            continue
        alt = row.get('alternative_titles') or {}
        keys = {
            normalize_title_key(alt.get('ja')),
            normalize_title_key(row.get('title')),
            normalize_title_key(alt.get('en')),
            *(normalize_title_key(s) for s in (alt.get('synonyms') or [])),
        }
        keys.discard('')
        for key in keys:
            mal_by_title[key].append(mal_id)

    extra_pairs = []
    # Stage A: exact normalized title/alias bucket, filtered through combine() before 1-to-1 check.
    for key, bgm_ids in bgm_by_title.items():
        mal_ids = mal_by_title.get(key)
        if not mal_ids:
            continue
        valid = []
        for left in bgm_ids:
            if left in used_bgm:
                continue
            for right in mal_ids:
                if right in used_mal:
                    continue
                if combine(bangumi_all.get(left), mal.get(right)) is not None:
                    valid.append((left, right))
        commit_valid_pairs(valid, bangumi_all, mal, used_bgm, used_mal, extra_pairs)

    # Stage B: partial-title / romanization-vs-kana fallback (e.g., "Rance 〜砂漠のガーディアン〜" vs "ランス ~砂漠のガーディアン~").
    # Bucket remaining unmapped items by year (allowing +-1 year) and require strong CJK substring overlap
    # (>= 5 consecutive CJK/kana chars) OR exact YYYY-MM-DD date + similarity >= 0.6.
    mal_by_year = defaultdict(list)
    for mal_id, row in mal.items():
        if mal_id in used_mal:
            continue
        if score_value(row.get('mean')) is None or not row.get('num_scoring_users'):
            continue
        year = date_year(row.get('start_date'))
        if year:
            mal_by_year[year].append(mal_id)

    fuzzy_valid = []
    for bgm_id in rated_bgm_ids:
        if bgm_id in used_bgm:
            continue
        bgm_row = bangumi_all[bgm_id]
        bgm_year = date_year(bgm_row.get('date'))
        if not bgm_year:
            continue
        bgm_key = strip_generic_suffix(normalize_title_key(bgm_row.get('name')))
        if not bgm_key:
            continue
        bgm_date = bgm_row.get('date') or ''
        for y in (bgm_year - 1, bgm_year, bgm_year + 1):
            for mal_id in mal_by_year.get(y, ()):
                if mal_id in used_mal:
                    continue
                mal_row = mal[mal_id]
                if combine(bgm_row, mal_row, allow_date_ep_fallback=False) is None:
                    continue
                alt = mal_row.get('alternative_titles') or {}
                mal_ja_key = strip_generic_suffix(normalize_title_key(alt.get('ja') or mal_row.get('title')))
                if not mal_ja_key:
                    continue
                cjk_overlap, cjk_ratio = cjk_overlap_stats(bgm_key, mal_ja_key)
                same_exact_date = len(bgm_date) == 10 and bgm_date == (mal_row.get('start_date') or '')
                sim = SequenceMatcher(None, bgm_key, mal_ja_key).ratio()
                if (cjk_overlap >= 5 and cjk_ratio >= 0.5) or (same_exact_date and sim >= 0.6):
                    fuzzy_valid.append((bgm_id, mal_id))

    commit_valid_pairs(fuzzy_valid, bangumi_all, mal, used_bgm, used_mal, extra_pairs)

    return extra_pairs


def date_year(value):
    prefix = (value or '')[:4]
    return int(prefix) if prefix.isdecimal() else None


def score_value(value):
    if not isinstance(value, (int, float)) or not 0 < value <= 10:
        return None
    return int(Decimal(str(value)) * 100)


def bgm_episode_candidates(left):
    candidates = set()
    infobox_eps = left.get('eps')
    main_eps = left.get('main_eps')
    sp_eps = left.get('sp_eps')
    if isinstance(infobox_eps, int) and infobox_eps > 0:
        candidates.add(infobox_eps)
    if isinstance(main_eps, int) and main_eps > 0:
        candidates.add(main_eps)
        if isinstance(sp_eps, int) and sp_eps > 0:
            candidates.add(main_eps + sp_eps)
    return candidates


def episodes_compatible(left, right, bgm_date, mal_date, *, allow_date_ep_fallback=True):
    mal_episodes = right.get('num_episodes')
    if right.get('status') != 'finished_airing' or not mal_episodes:
        return True
    candidates = bgm_episode_candidates(left)
    if not candidates:
        return True
    if mal_episodes in candidates:
        return True
    if not allow_date_ep_fallback:
        return False
    same_exact_date = bool(bgm_date and len(bgm_date) == 10 and bgm_date == (mal_date or ''))
    if not same_exact_date:
        return False
    # Never match a 1-episode movie/special to a multi-episode series (>= 4 eps).
    if (mal_episodes == 1 and min(candidates) >= 4) or (max(candidates) == 1 and mal_episodes >= 4):
        return False
    return any(abs(b - mal_episodes) <= 2 or (max(b, mal_episodes) / min(b, mal_episodes) <= 1.6) for b in candidates)


def combine(left, right, reasons=None, *, allow_date_ep_fallback=True):
    if not left or not right:
        if reasons is not None:
            reasons['missing_side'] += 1
        return None
    rating = left.get('rating') or {}
    bgm_score, mal_score = score_value(rating.get('score')), score_value(right.get('mean'))
    if bgm_score is None or mal_score is None or not rating.get('total') or not right.get('num_scoring_users'):
        if reasons is not None:
            reasons['missing_score'] += 1
        return None
    bgm_date, mal_date = left.get('date'), right.get('start_date')
    bgm_year, mal_year = date_year(bgm_date), date_year(mal_date)
    if bgm_year and mal_year and abs(bgm_year - mal_year) > 1:
        if reasons is not None:
            reasons['year_mismatch'] += 1
        return None
    if not episodes_compatible(left, right, bgm_date, mal_date, allow_date_ep_fallback=allow_date_ep_fallback):
        if reasons is not None:
            reasons['episode_mismatch'] += 1
        return None
    alternative = right.get('alternative_titles') or {}
    title = left.get('name_cn') or left.get('name') or right['title']
    aliases = sorted({text for text in [
        left.get('name'),
        *(left.get('aliases') or []),
        right.get('title'),
        alternative.get('en'),
        alternative.get('ja'),
        *(alternative.get('synonyms') or []),
    ] if text and text != title})
    return {'bangumi_id': left['id'], 'mal_id': right['id'], 'title': title, 'aliases': aliases,
            'date': bgm_date or mal_date or '', 'format': right.get('media_type') or 'unknown',
            'bangumi_score': bgm_score, 'mal_score': mal_score,
            'bangumi_votes': rating['total'], 'mal_votes': right['num_scoring_users'],
            'bangumi_nsfw': left.get('nsfw'), 'mal_content_genres': mal_content_genres(right)}


def matches_scope(data):
    return bool(data.get('generated_at') and data.get('candidate_limit') == POOL_SIZE
                and data.get('includes_nsfw') is True
                and data.get('includes_mal_nsfw') is True
                and data.get('secondary_title_matched') is True
                and data.get('conflict_disambiguated') is True
                and data.get('includes_bgm_aliases') is True
                and data.get('includes_episode_split') is True
                and data.get('bangumi_candidates', 0) > 0
                and data.get('mal_candidates', 0) > 0 and data.get('entries'))


def write_dataset(data):
    destination = ROOT / 'site' / 'data.json'
    temporary = destination.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temporary.replace(destination)


def needs_bangumi_nsfw(data):
    return any('bangumi_nsfw' not in entry for entry in data.get('entries', []))


def needs_mal_genres(data):
    return any('mal_content_genres' not in entry for entry in data.get('entries', []))


def snapshot_needs_metadata(data):
    return needs_bangumi_nsfw(data) or needs_mal_genres(data)


def read_snapshot():
    data = json.loads((ROOT / 'site' / 'data.json').read_text(encoding='utf-8'))
    if not matches_scope(data):
        raise RuntimeError('No complete published ranking snapshot to backfill.')
    return data


def backfill_bangumi_nsfw():
    data = read_snapshot()
    if not needs_bangumi_nsfw(data):
        return
    subjects, _ = load_bangumi_archive(Api(''), include_episodes=False)
    for entry in data['entries']:
        if 'bangumi_nsfw' not in entry:
            entry['bangumi_nsfw'] = subjects.get(entry['bangumi_id'], {}).get('nsfw')
    counts = Counter(entry['bangumi_nsfw'] for entry in data['entries'])
    if not counts[True] and not counts[False]:
        raise RuntimeError('The archive did not provide any Bangumi NSFW flags for the snapshot.')
    write_dataset(data)
    print(f'Bangumi NSFW flags: {counts[True]} marked, {counts[False]} unmarked, {counts[None]} unknown.', flush=True)


def read_mal_client_id():
    client_id = os.environ.get('MAL_CLIENT_ID', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', client_id):
        raise RuntimeError('Set MAL_CLIENT_ID to the official API client ID.')
    return client_id


def backfill_mal_genres():
    data = read_snapshot()
    if not needs_mal_genres(data):
        return
    pending = {entry['mal_id'] for entry in data['entries'] if 'mal_content_genres' not in entry}
    found = {}
    api = Api(read_mal_client_id())
    for ranking_type in ('all', 'bypopularity'):
        rows = ranked_mal_by_type(api, ranking_type, fields='genres')
        for mal_id in pending.intersection(rows):
            genres = mal_content_genres(rows[mal_id])
            if genres is not None:
                found[mal_id] = genres
        pending.difference_update(found)
        if not pending:
            break
    if not found:
        raise RuntimeError('MAL did not return the genres field for any matched anime in the snapshot.')
    for entry in data['entries']:
        if 'mal_content_genres' not in entry:
            entry['mal_content_genres'] = found.get(entry['mal_id'])
    counts = Counter(genre for entry in data['entries'] for genre in entry['mal_content_genres'] or [])
    unknown = sum(entry['mal_content_genres'] is None for entry in data['entries'])
    write_dataset(data)
    print(f'MAL genres: {dict(counts)}, {unknown} unknown.', flush=True)


def update(client_id):
    api = Api(client_id)
    bangumi_all, bangumi_rated = load_bangumi_archive(api)
    mapping_rows = api.get(MAPPING, min_delay=0)

    # Pull full MAL catalog via all + bypopularity (stops automatically at end of list, ~45-60s total).
    mal_all = ranked_mal_by_type(api, 'all', POOL_SIZE, include_nsfw=True)
    mal_pop = ranked_mal_by_type(api, 'bypopularity', POOL_SIZE, include_nsfw=True)
    mal = {**mal_pop, **mal_all}
    print(f'MAL full union pool: {len(mal)} entries.', flush=True)

    primary_pairs, rescued_conflicts = resolve_mapping_pairs(mapping_rows, bangumi_all, mal)
    print(f'Primary mapped pairs: {len(primary_pairs)} (rescued {rescued_conflicts} duplicate-ID conflicts).', flush=True)

    # Secondary strict 1-to-1 title matcher for entries missing from BangumiExtLinker (e.g., Rance 01).
    secondary_pairs = match_unmapped_by_title(bangumi_all, bangumi_rated, mal, primary_pairs)
    print(f'Secondary title-matched pairs added: {len(secondary_pairs)}.', flush=True)

    all_pairs = primary_pairs + secondary_pairs
    reasons = Counter()
    entries = []
    for left, right in all_pairs:
        entry = combine(bangumi_all.get(left), mal.get(right), reasons=reasons)
        if entry is not None:
            entries.append(entry)
    if not entries:
        raise RuntimeError('No matched titles had valid scores on both sites; keeping the last published data.')
    entries.sort(key=lambda row: (-(row['bangumi_score'] + row['mal_score']), row['bangumi_id']))
    data = {
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'candidate_limit': POOL_SIZE,
        'bangumi_candidates': len(bangumi_rated),
        'mal_candidates': len(mal),
        'mapped_candidates': len(all_pairs),
        'rescued_conflicts': rescued_conflicts,
        'secondary_matched_count': len(secondary_pairs),
        'includes_nsfw': True,
        'includes_mal_nsfw': True,
        'secondary_title_matched': True,
        'conflict_disambiguated': True,
        'includes_bgm_aliases': True,
        'includes_episode_split': True,
        'entries': entries,
    }
    write_dataset(data)
    print(f'Published dataset: {len(entries)} titles (filtered reasons: {dict(reasons)}).', flush=True)


if __name__ == '__main__':
    import sys

    try:
        if sys.argv[1:] in (['--backfill-nsfw'], ['--backfill-metadata']):
            backfill_bangumi_nsfw()
            if sys.argv[1:] == ['--backfill-metadata']:
                backfill_mal_genres()
        else:
            update(read_mal_client_id())
    except (RuntimeError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(f'Update failed: {error}') from None
