"""Build the public dataset from the two official rating APIs."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import parse_qs, urlencode, urlsplit


ROOT = Path(__file__).resolve().parent
BANGUMI = 'https://api.bgm.tv/v0'
MAL = 'https://api.myanimelist.net/v2'
JIKAN = 'https://api.jikan.moe/v4'
MAPPING = 'https://rhilip.github.io/BangumiExtLinker/data/anime_map.json'
POOL_SIZE = 10_000
BANGUMI_RANK_WINDOW = 250
DETAIL_BATCH_SIZE = 200
MAL_FIELDS = 'mean,num_scoring_users,alternative_titles,start_date,media_type,num_episodes,status,nsfw'


class ApiStatusError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, client_id, bangumi_token=''):
        self.client_id = client_id
        self.bangumi_token = bangumi_token
        self.last_request = {}

    def get(self, url, *, payload=None, missing_ok=False, redirect_budget=2, min_delay=None, retries=0):
        host = urlsplit(url).hostname
        options = ['header = "Accept: application/json"',
                   'user-agent = "genlier/anime-scoreboard (https://github.com/genlier/anime-scoreboard)"']
        if host == 'api.myanimelist.net':
            options.append('header = ' + json.dumps('X-MAL-CLIENT-ID: ' + self.client_id))
        if host == 'api.bgm.tv' and self.bangumi_token:
            options.append('header = ' + json.dumps('Authorization: Bearer ' + self.bangumi_token))
        if payload is not None:
            options.extend(['header = "Content-Type: application/json"',
                            'data-binary = ' + json.dumps(json.dumps(payload))])
        delay = min_delay if min_delay is not None else (1.05 if host == 'api.jikan.moe' else 0.45)
        time.sleep(max(0, self.last_request.get(host, 0) + delay - time.monotonic()))
        self.last_request[host] = time.monotonic()
        # The client ID goes over stdin, so it stays out of process listings and command logs.
        curl = 'curl.exe' if os.name == 'nt' else 'curl'
        try:
            response = subprocess.run(
                [curl, '-q', '--noproxy', '*', '--proto', '=https', '--silent', '--show-error', '--fail',
                 '--connect-timeout', '8', '--max-time', '15',
                 '--config', '-', '--write-out', '\n%{http_code}\n%{redirect_url}', '--url', url],
                input=('\n'.join(options) + '\n').encode(), capture_output=True, timeout=25,
            )
        except subprocess.TimeoutExpired:
            if retries < 2:
                time.sleep(2 * (retries + 1))
                return self.get(url, payload=payload, missing_ok=missing_ok, redirect_budget=redirect_budget,
                                min_delay=min_delay, retries=retries + 1)
            raise RuntimeError(f'Could not complete a direct curl request to {host}: TimeoutExpired') from None
        except FileNotFoundError as error:
            raise RuntimeError(f'Could not complete a direct curl request to {host}: {error.__class__.__name__}') from None
        rest, _, redirect = response.stdout.rpartition(b'\n')
        body, _, status = rest.rpartition(b'\n')
        if (status == b'429' or status.startswith(b'5') or (response.returncode in (18, 28, 35, 52, 56) and status in (b'', b'000', b'200'))) and retries < 2:
            time.sleep(2 * (retries + 1))
            return self.get(url, payload=payload, missing_ok=missing_ok, redirect_budget=redirect_budget,
                            min_delay=min_delay, retries=retries + 1)
        if status == b'404' and missing_ok:
            return None
        if status in (b'301', b'302', b'303', b'307', b'308') and payload is None:
            target = urlsplit(redirect.decode(errors='replace'))
            original = urlsplit(url)
            same_origin = target.scheme == 'https' and target.netloc == original.netloc
            same_ranking_page = (original.path.rstrip('/') == target.path.rstrip('/') == '/v2/anime/ranking'
                                 and parse_qs(original.query) == parse_qs(target.query))
            detail_redirect = bool(missing_ok and re.fullmatch(r'/v(?:0/subjects|2/anime)/\d+/?', target.path))
            if redirect_budget and same_origin and (same_ranking_page or detail_redirect):
                return self.get(target.geturl(), missing_ok=missing_ok, redirect_budget=redirect_budget - 1,
                                min_delay=min_delay)
            if missing_ok:
                return None
            destination = target.hostname or 'no host in Location'
            raise ApiStatusError(status, f'{host} sent HTTP {status.decode()} redirect to {destination}; '
                                        f'path match: {original.path.rstrip("/") == target.path.rstrip("/")}; '
                                        f'query match: {parse_qs(original.query) == parse_qs(target.query)}.')
        if status in (b'401', b'403') and host == 'api.myanimelist.net':
            raise RuntimeError(f'MyAnimeList HTTP {status.decode()}. Check the API application and MAL_CLIENT_ID.')
        if status in (b'401', b'403') and host == 'api.bgm.tv':
            raise RuntimeError(f'Bangumi HTTP {status.decode()}. Check BANGUMI_ACCESS_TOKEN and the account permissions.')
        if response.returncode and status in (b'', b'000', b'200'):
            raise RuntimeError(f'Direct curl request to {host} failed (curl code {response.returncode}).')
        if status != b'200':
            raise ApiStatusError(status, f'{host} did not return HTTP 200 (status {status.decode(errors="replace")}).')
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            if retries < 4:
                time.sleep(2 * (retries + 1))
                return self.get(url, payload=payload, missing_ok=missing_ok, redirect_budget=redirect_budget,
                                min_delay=min_delay, retries=retries + 1)
            raise


def bangumi_rank_query(first, last, nsfw=None):
    return {'keyword': '', 'sort': 'rank',
            'filter': {'type': [2], 'rank': [f'>{first - 1}', f'<={last}'], 'nsfw': nsfw}}


def verify_bangumi_access(api):
    endpoint = f'{BANGUMI}/search/subjects?limit=20'
    for first, last in ((9751, 10000), (8001, 8250), (1, 250)):
        inclusive = api.get(endpoint, payload=bangumi_rank_query(first, last))
        if any(row.get('nsfw') is True for row in inclusive['data']):
            return
        ordinary = api.get(endpoint, payload=bangumi_rank_query(first, last, nsfw=False))
        if inclusive['total'] > ordinary['total']:
            entries = ranked_bangumi_window(api, first, last)
            if any(row.get('nsfw') is True for row in entries.values()):
                return
    raise RuntimeError('Bangumi R18 visibility could not be verified. Check which account issued the token '
                       'and whether it has been registered for at least 60 days.')


def ranked_bangumi_window(api, first, last):
    entries = {}
    payload = bangumi_rank_query(first, last)
    offset = 0
    expected = None
    while expected is None or offset < expected:
        size = 20 if expected is None else min(20, expected - offset)
        query = urlencode({'limit': size, 'offset': offset})
        response = api.get(f'{BANGUMI}/search/subjects?{query}', payload=payload)
        page = response['data']
        expected = response['total']
        if not page:
            break
        for row in page:
            rank = row['rating']['rank']
            if not first <= rank <= last:
                raise RuntimeError(f'Bangumi returned out-of-range rank {rank} for {first}–{last}.')
            entries[row['id']] = row
        offset += len(page)
    if len(entries) != expected:
        raise RuntimeError(f'Bangumi ranks {first}–{last} returned {len(entries)} unique candidates, expected {expected}.')
    return entries


def ranked_bangumi(api):
    entries = {}
    for first in range(1, POOL_SIZE + 1, BANGUMI_RANK_WINDOW):
        last = min(first + BANGUMI_RANK_WINDOW - 1, POOL_SIZE)
        entries.update(ranked_bangumi_window(api, first, last))
        if last % 1000 == 0 or last == POOL_SIZE:
            print(f'Bangumi: checked ranks 1–{last}, {len(entries)} public candidates.', flush=True)
    if not entries:
        raise RuntimeError('Bangumi returned no ranked public candidates.')
    return entries


def mal_ranking_page(api, offset, size, include_nsfw=True, ranking_type='all'):
    params = {'ranking_type': ranking_type, 'limit': size, 'offset': offset, 'fields': MAL_FIELDS}
    if include_nsfw:
        params['nsfw'] = 'true'
    query = urlencode(params)
    return api.get(f'{MAL}/anime/ranking?{query}')['data']


def ranked_mal_by_type(api, ranking_type, limit_total=POOL_SIZE, include_nsfw=True):
    mal = {}
    page_size = min(500, limit_total)
    for offset in range(0, limit_total, page_size):
        size = min(page_size, limit_total - offset)
        page = mal_ranking_page(api, offset, size, include_nsfw=include_nsfw, ranking_type=ranking_type)
        for result in page:
            row = result['node']
            mal[row['id']] = row
        if len(page) < size:
            break
    return mal


def mal_ranking_tail(api):
    # Probe nsfw=true support on the ranking endpoint first, falling back cleanly if rejected.
    include_nsfw = True
    page_size = min(500, POOL_SIZE)
    while True:
        tail_offset = (POOL_SIZE - 1) // page_size * page_size
        tail_size = POOL_SIZE - tail_offset
        try:
            tail = mal_ranking_page(api, tail_offset, tail_size, include_nsfw=include_nsfw)
        except ApiStatusError as error:
            if error.status == b'400' and include_nsfw:
                include_nsfw = False
                continue
            if error.status == b'400' and page_size > 100:
                page_size = 100
                continue
            raise RuntimeError(f'MyAnimeList ranking offset {tail_offset}, limit {tail_size}: {error}') from None
        if len(tail) == tail_size:
            return page_size, tail_offset, tail, include_nsfw
        if page_size > 100:
            page_size = 100
        else:
            raise RuntimeError(f'MyAnimeList ranking offset {tail_offset} returned {len(tail)} of {tail_size} rows.')


def ranked_mal(api, tail_page):
    page_size, tail_offset, tail, include_nsfw = tail_page
    mal = {}
    for offset in range(0, POOL_SIZE, page_size):
        size = min(page_size, POOL_SIZE - offset)
        try:
            page = tail if offset == tail_offset else mal_ranking_page(api, offset, size, include_nsfw=include_nsfw)
        except ApiStatusError as error:
            raise RuntimeError(f'MyAnimeList ranking offset {offset}, limit {size}: {error}') from None
        if len(page) != size:
            raise RuntimeError(f'MyAnimeList ranking offset {offset} returned {len(page)} of {size} rows.')
        for result in page:
            if 0 < result['ranking']['rank'] <= POOL_SIZE:
                row = result['node']
                mal[row['id']] = row
        if (offset + size) % 1000 == 0 or offset + size == POOL_SIZE:
            print(f'MyAnimeList: checked {offset + size} ranked positions (nsfw={include_nsfw}).', flush=True)
    if len(mal) != POOL_SIZE:
        raise RuntimeError(f'MyAnimeList returned {len(mal)} unique candidates, expected {POOL_SIZE}.')
    return mal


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
        if normalized and normalized.get('id') == item_id and normalized.get('mean') is not None:
            return normalized, 'jikan'
    except (RuntimeError, ValueError, KeyError, TypeError):
        pass
    return (row if row and row.get('id') == item_id else None), 'mal'


def unique_pairs(rows):
    pairs = set()
    for row in rows:
        left, right = str(row.get('bgm_id', '')), str(row.get('mal_id', ''))
        if left.isascii() and left.isdecimal() and right.isascii() and right.isdecimal():
            pairs.add((int(left), int(right)))
    left_count = Counter(left for left, _ in pairs)
    right_count = Counter(right for _, right in pairs)
    return sorted((left, right) for left, right in pairs if left_count[left] == right_count[right] == 1)


def date_year(value):
    prefix = (value or '')[:4]
    return int(prefix) if prefix.isdecimal() else None


def score_value(value):
    if not isinstance(value, (int, float)) or not 0 < value <= 10:
        return None
    return int(Decimal(str(value)) * 100)


def combine(left, right, reasons=None):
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
    bgm_episodes, mal_episodes = left.get('eps'), right.get('num_episodes')
    if right.get('status') == 'finished_airing' and bgm_episodes and mal_episodes and bgm_episodes != mal_episodes:
        if reasons is not None:
            reasons['episode_mismatch'] += 1
        return None
    alternative = right.get('alternative_titles') or {}
    title = left.get('name_cn') or left.get('name') or right['title']
    aliases = sorted({text for text in [left.get('name'), right.get('title'), alternative.get('en'),
                                      alternative.get('ja'), *(alternative.get('synonyms') or [])] if text and text != title})
    return {'bangumi_id': left['id'], 'mal_id': right['id'], 'title': title, 'aliases': aliases,
            'date': bgm_date or mal_date or '', 'format': right.get('media_type') or 'unknown',
            'bangumi_score': bgm_score, 'mal_score': mal_score,
            'bangumi_votes': rating['total'], 'mal_votes': right['num_scoring_users']}


def fetch_missing(api, entries, ids, url_pattern, source):
    missing = [item_id for item_id in ids if item_id not in entries]
    jikan_hits = 0
    for start in range(0, len(missing), DETAIL_BATCH_SIZE):
        batch = missing[start:start + DETAIL_BATCH_SIZE]
        for item_id in batch:
            if source == 'MyAnimeList':
                row, via = fetch_mal_item(api, item_id, allow_jikan=True)
                if via == 'jikan':
                    jikan_hits += 1
            else:
                row = api.get(url_pattern.format(item_id=item_id), missing_ok=True)
            if row and row.get('id') == item_id:
                entries[item_id] = row
        checked = start + len(batch)
        extra = f' (Jikan fallback hits: {jikan_hits})' if source == 'MyAnimeList' and jikan_hits else ''
        print(f'{source}: checked {checked}/{len(missing)} additional IDs{extra}.', flush=True)
        if checked < len(missing):
            time.sleep(2)


def matches_scope(data):
    return bool(data.get('generated_at') and data.get('candidate_limit') == POOL_SIZE
                and data.get('includes_nsfw') is True
                and data.get('includes_mal_nsfw') is True
                and 0 < data.get('bangumi_candidates', 0) <= POOL_SIZE
                and data.get('mal_candidates') == POOL_SIZE and data.get('entries'))


def write_dataset(data):
    destination = ROOT / 'site' / 'data.json'
    temporary = destination.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temporary.replace(destination)


def backfill_missing_from_snapshot(client_id, bangumi_token, snapshot_path):
    """Fast backfill: pull MAL all + bypopularity with nsfw=true (~25s), then GET only missing Bangumi subjects."""
    previous = json.loads(Path(snapshot_path).read_text(encoding='utf-8'))
    existing_entries = {row['bangumi_id']: row for row in previous.get('entries') or []}
    if not existing_entries:
        raise RuntimeError('Previous snapshot has no entries to backfill.')
    print(f'Backfill mode: loaded {len(existing_entries)} existing titles from snapshot.', flush=True)

    api = Api(client_id, bangumi_token)
    # Single fast GET probe to confirm Bangumi R18 visibility and MAL NSFW access.
    bgm_r18_probe = api.get(f'{BANGUMI}/subjects/43368', missing_ok=True)
    if not bgm_r18_probe or bgm_r18_probe.get('id') != 43368:
        raise RuntimeError('Bangumi R18 subject probe (43368) failed; check BANGUMI_ACCESS_TOKEN.')
    probe_row, probe_via = fetch_mal_item(api, 40750, allow_jikan=True)
    print(f'Probes OK: Bangumi R18 visible; MAL 40750 via={probe_via}, '
          f'mean={probe_row.get("mean") if probe_row else None}, '
          f'votes={probe_row.get("num_scoring_users") if probe_row else None}.', flush=True)

    mapping = unique_pairs(api.get(MAPPING))
    mal_all = ranked_mal_by_type(api, 'all', POOL_SIZE, include_nsfw=True)
    mal_pop = ranked_mal_by_type(api, 'bypopularity', POOL_SIZE, include_nsfw=True)
    mal = {**mal_pop, **mal_all}
    print(f'MAL fast scan complete: all={len(mal_all)}, bypopularity={len(mal_pop)}, union={len(mal)}.', flush=True)

    # Select mapped pairs not yet in the dataset where MAL has valid scores and either:
    # - MAL marks them as NSFW (gray/black, previously hidden), OR
    # - they are inside MAL top 10,000 ranked all.
    candidate_pairs = []
    for left, right in mapping:
        if left in existing_entries:
            continue
        m = mal.get(right)
        if not m or m.get('mean') is None or not m.get('num_scoring_users'):
            continue
        if m.get('nsfw') in ('gray', 'black') or right in mal_all:
            candidate_pairs.append((left, right))
    print(f'Missing MAL-scored candidates to fetch from Bangumi: {len(candidate_pairs)}.', flush=True)

    bangumi = {}
    failed_bgm = 0
    for idx, (left, _) in enumerate(candidate_pairs, start=1):
        try:
            row = api.get(f'{BANGUMI}/subjects/{left}', missing_ok=True, min_delay=0.3)
            if row and row.get('id') == left:
                bangumi[left] = row
        except RuntimeError:
            failed_bgm += 1
        if idx % 100 == 0 or idx == len(candidate_pairs):
            print(f'Bangumi backfill GET: {idx}/{len(candidate_pairs)} checked '
                  f'(fetched {len(bangumi)}, skipped {failed_bgm}).', flush=True)

    reasons = Counter()
    added = 0
    for left, right in candidate_pairs:
        bgm_row = bangumi.get(left)
        if not bgm_row:
            reasons['missing_bgm'] += 1
            continue
        bgm_rank = (bgm_row.get('rating') or {}).get('rank') or 0
        # Keep if inside Bangumi top 10,000 OR inside MAL top 10,000 ranked all.
        if not (0 < bgm_rank <= POOL_SIZE or right in mal_all):
            reasons['outside_rank_pool'] += 1
            continue
        entry = combine(bgm_row, mal.get(right), reasons=reasons)
        if entry is not None:
            existing_entries[left] = entry
            added += 1

    entries = sorted(existing_entries.values(),
                     key=lambda row: (-(row['bangumi_score'] + row['mal_score']), row['bangumi_id']))
    data = {
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'candidate_limit': POOL_SIZE,
        'bangumi_candidates': previous.get('bangumi_candidates') or POOL_SIZE,
        'mal_candidates': len(mal_all) or previous.get('mal_candidates') or POOL_SIZE,
        'mapped_candidates': max(previous.get('mapped_candidates') or 0, len(entries)),
        'includes_nsfw': True,
        'includes_mal_nsfw': True,
        'entries': entries,
    }
    write_dataset(data)
    print(f'Backfill complete: added {added} titles (filtered reasons: {dict(reasons)}). '
          f'Total published: {len(entries)} titles.', flush=True)


def update(client_id, bangumi_token):
    api = Api(client_id, bangumi_token)
    verify_bangumi_access(api)
    print('Bangumi: account can query R18 entries. Collecting both rating categories.', flush=True)
    tail_page = mal_ranking_tail(api)
    print(f'MyAnimeList: last ranking page available from offset {tail_page[1]} '
          f'({len(tail_page[2])} entries, nsfw={tail_page[3]}).', flush=True)
    # One worker per rating site keeps each site's requests paced while overlapping network waits.
    with ThreadPoolExecutor(max_workers=2) as pool:
        print('Collecting ranked candidates by source.', flush=True)
        bangumi_fetch = pool.submit(ranked_bangumi, api)
        mal_fetch = pool.submit(ranked_mal, api, tail_page)
        mapping = unique_pairs(api.get(MAPPING))
        bangumi, mal = bangumi_fetch.result(), mal_fetch.result()
        bangumi_candidates, mal_candidates = len(bangumi), len(mal)
        pairs = [(left, right) for left, right in mapping if left in bangumi or right in mal]
        print(f'Candidates from verified ranking endpoints: Bangumi {bangumi_candidates}, MAL {mal_candidates}. '
              f'Mapped pairs: {len(pairs)}.', flush=True)
        print('Fetching missing counterpart scores in batches.', flush=True)
        left_fetch = pool.submit(fetch_missing, api, bangumi, [left for left, _ in pairs],
                                 f'{BANGUMI}/subjects/{{item_id}}', 'Bangumi')
        right_fetch = pool.submit(fetch_missing, api, mal, [right for _, right in pairs],
                                  '', 'MyAnimeList')
        left_fetch.result()
        right_fetch.result()

    reasons = Counter()
    entries = []
    for left, right in pairs:
        entry = combine(bangumi.get(left), mal.get(right), reasons=reasons)
        if entry is not None:
            entries.append(entry)
    if not entries:
        raise RuntimeError('No matched titles had valid scores on both sites; keeping the last published data.')
    entries.sort(key=lambda row: (-(row['bangumi_score'] + row['mal_score']), row['bangumi_id']))
    data = {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'candidate_limit': POOL_SIZE, 'bangumi_candidates': bangumi_candidates, 'mal_candidates': mal_candidates,
            'mapped_candidates': len(pairs), 'includes_nsfw': True, 'includes_mal_nsfw': True, 'entries': entries}
    write_dataset(data)
    print(f'Published dataset: {len(entries)} titles (filtered reasons: {dict(reasons)}).', flush=True)


if __name__ == '__main__':
    client_id = os.environ.get('MAL_CLIENT_ID', '').strip()
    if not client_id:
        raise SystemExit('Set MAL_CLIENT_ID before refreshing the dataset.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', client_id):
        raise SystemExit('MAL_CLIENT_ID does not look like an API client ID.')
    bangumi_token = os.environ.get('BANGUMI_ACCESS_TOKEN', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9._~+/-]+={0,2}', bangumi_token):
        raise SystemExit('Set BANGUMI_ACCESS_TOKEN to the token value without the Bearer prefix.')
    backfill_snapshot = os.environ.get('BACKFILL_SNAPSHOT', '').strip()
    try:
        if backfill_snapshot:
            backfill_missing_from_snapshot(client_id, bangumi_token, backfill_snapshot)
        else:
            update(client_id, bangumi_token)
    except (RuntimeError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(f'Update failed: {error}') from None
