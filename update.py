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
MAPPING = 'https://rhilip.github.io/BangumiExtLinker/data/anime_map.json'
POOL_SIZE = 10_000
BANGUMI_RANK_WINDOW = 250
DETAIL_BATCH_SIZE = 200
MAL_FIELDS = 'mean,num_scoring_users,alternative_titles,start_date,media_type,num_episodes,status'


class ApiStatusError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, client_id, bangumi_token=''):
        self.client_id = client_id
        self.bangumi_token = bangumi_token
        self.last_request = {}

    def get(self, url, *, payload=None, missing_ok=False, redirect_budget=2):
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
        time.sleep(max(0, self.last_request.get(host, 0) + 0.55 - time.monotonic()))
        self.last_request[host] = time.monotonic()
        # The client ID goes over stdin, so it stays out of process listings and command logs.
        curl = 'curl.exe' if os.name == 'nt' else 'curl'
        try:
            response = subprocess.run(
                [curl, '-q', '--noproxy', '*', '--proto', '=https', '--silent', '--show-error', '--fail',
                 '--connect-timeout', '8', '--max-time', '20', '--retry', '2', '--retry-max-time', '45',
                 '--config', '-', '--write-out', '\n%{http_code}\n%{redirect_url}', '--url', url],
                input=('\n'.join(options) + '\n').encode(), capture_output=True, timeout=70,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f'Could not complete a direct curl request to {host}: {error.__class__.__name__}') from None
        rest, _, redirect = response.stdout.rpartition(b'\n')
        body, _, status = rest.rpartition(b'\n')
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
                return self.get(target.geturl(), missing_ok=missing_ok, redirect_budget=redirect_budget - 1)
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
        return json.loads(body)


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


def mal_ranking_page(api, offset, size):
    query = urlencode({'ranking_type': 'all', 'limit': size, 'offset': offset, 'fields': MAL_FIELDS})
    return api.get(f'{MAL}/anime/ranking?{query}')['data']


def mal_ranking_tail(api):
    # Use larger supported pages to cut the number of requests for deep ranks.
    page_size = min(500, POOL_SIZE)
    while True:
        tail_offset = (POOL_SIZE - 1) // page_size * page_size
        tail_size = POOL_SIZE - tail_offset
        try:
            tail = mal_ranking_page(api, tail_offset, tail_size)
        except ApiStatusError as error:
            if error.status == b'400' and page_size > 100:
                page_size = 100
                continue
            raise RuntimeError(f'MyAnimeList ranking offset {tail_offset}, limit {tail_size}: {error}') from None
        if len(tail) == tail_size:
            return page_size, tail_offset, tail
        if page_size > 100:
            page_size = 100
        else:
            raise RuntimeError(f'MyAnimeList ranking offset {tail_offset} returned {len(tail)} of {tail_size} rows.')


def ranked_mal(api, tail_page):
    page_size, tail_offset, tail = tail_page
    mal = {}
    for offset in range(0, POOL_SIZE, page_size):
        size = min(page_size, POOL_SIZE - offset)
        try:
            page = tail if offset == tail_offset else mal_ranking_page(api, offset, size)
        except ApiStatusError as error:
            raise RuntimeError(f'MyAnimeList ranking offset {offset}, limit {size}: {error}') from None
        if len(page) != size:
            raise RuntimeError(f'MyAnimeList ranking offset {offset} returned {len(page)} of {size} rows.')
        for result in page:
            if 0 < result['ranking']['rank'] <= POOL_SIZE:
                row = result['node']
                mal[row['id']] = row
        if (offset + size) % 1000 == 0 or offset + size == POOL_SIZE:
            print(f'MyAnimeList: checked {offset + size} ranked positions.', flush=True)
    if len(mal) != POOL_SIZE:
        raise RuntimeError(f'MyAnimeList returned {len(mal)} unique candidates, expected {POOL_SIZE}.')
    return mal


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


def combine(left, right):
    if not left or not right:
        return None
    rating = left.get('rating') or {}
    bgm_score, mal_score = score_value(rating.get('score')), score_value(right.get('mean'))
    if bgm_score is None or mal_score is None or not rating.get('total') or not right.get('num_scoring_users'):
        return None
    bgm_date, mal_date = left.get('date'), right.get('start_date')
    bgm_year, mal_year = date_year(bgm_date), date_year(mal_date)
    if bgm_year and mal_year and abs(bgm_year - mal_year) > 1:
        return None
    bgm_episodes, mal_episodes = left.get('eps'), right.get('num_episodes')
    if right.get('status') == 'finished_airing' and bgm_episodes and mal_episodes and bgm_episodes != mal_episodes:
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
    for start in range(0, len(missing), DETAIL_BATCH_SIZE):
        batch = missing[start:start + DETAIL_BATCH_SIZE]
        for item_id in batch:
            row = api.get(url_pattern.format(item_id=item_id), missing_ok=True)
            if row and row.get('id') == item_id:
                entries[item_id] = row
        checked = start + len(batch)
        print(f'{source}: checked {checked}/{len(missing)} additional IDs.', flush=True)
        if checked < len(missing):
            time.sleep(3)


def matches_scope(data):
    return bool(data.get('generated_at') and data.get('candidate_limit') == POOL_SIZE
                and data.get('includes_nsfw') is True
                and 0 < data.get('bangumi_candidates', 0) <= POOL_SIZE
                and data.get('mal_candidates') == POOL_SIZE and data.get('entries'))


def update(client_id, bangumi_token):
    api = Api(client_id, bangumi_token)
    verify_bangumi_access(api)
    print('Bangumi: account can query R18 entries. Collecting both rating categories.', flush=True)
    tail_page = mal_ranking_tail(api)
    print(f'MyAnimeList: last ranking page available from offset {tail_page[1]} ({len(tail_page[2])} entries).', flush=True)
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
        query = urlencode({'fields': MAL_FIELDS})
        left_fetch = pool.submit(fetch_missing, api, bangumi, [left for left, _ in pairs],
                                 f'{BANGUMI}/subjects/{{item_id}}', 'Bangumi')
        right_fetch = pool.submit(fetch_missing, api, mal, [right for _, right in pairs],
                                  f'{MAL}/anime/{{item_id}}?{query}', 'MyAnimeList')
        left_fetch.result()
        right_fetch.result()

    entries = []
    for left, right in pairs:
        entry = combine(bangumi.get(left), mal.get(right))
        if entry is not None:
            entries.append(entry)
    if not entries:
        raise RuntimeError('No matched titles had valid scores on both sites; keeping the last published data.')
    entries.sort(key=lambda row: (-(row['bangumi_score'] + row['mal_score']), row['bangumi_id']))
    data = {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'candidate_limit': POOL_SIZE, 'bangumi_candidates': bangumi_candidates, 'mal_candidates': mal_candidates,
            'mapped_candidates': len(pairs), 'includes_nsfw': True, 'entries': entries}
    destination = ROOT / 'site' / 'data.json'
    temporary = destination.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temporary.replace(destination)
    print(f'Published dataset: {len(entries)} titles.', flush=True)


if __name__ == '__main__':
    client_id = os.environ.get('MAL_CLIENT_ID', '').strip()
    if not client_id:
        raise SystemExit('Set MAL_CLIENT_ID before refreshing the dataset.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', client_id):
        raise SystemExit('MAL_CLIENT_ID does not look like an API client ID.')
    bangumi_token = os.environ.get('BANGUMI_ACCESS_TOKEN', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9._~+/-]+={0,2}', bangumi_token):
        raise SystemExit('Set BANGUMI_ACCESS_TOKEN to the token value without the Bearer prefix.')
    try:
        update(client_id, bangumi_token)
    except (RuntimeError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(f'Update failed: {error}') from None
