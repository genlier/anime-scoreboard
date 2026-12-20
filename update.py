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
from urllib.parse import urlencode, urlsplit


ROOT = Path(__file__).resolve().parent
BANGUMI = 'https://api.bgm.tv/v0'
MAL = 'https://api.myanimelist.net/v2'
MAPPING = 'https://rhilip.github.io/BangumiExtLinker/data/anime_map.json'
POOL_SIZE = 1000
MAL_FIELDS = 'mean,num_scoring_users,alternative_titles,start_date,media_type,num_episodes,status'


class Api:
    def __init__(self, client_id):
        self.client_id = client_id
        self.last_request = {}

    def get(self, url, *, payload=None, missing_ok=False, redirect_budget=2):
        host = urlsplit(url).hostname
        options = ['header = "Accept: application/json"',
                   'user-agent = "genlier/anime-scoreboard (https://github.com/genlier/anime-scoreboard)"']
        if host == 'api.myanimelist.net':
            options.append('header = ' + json.dumps('X-MAL-CLIENT-ID: ' + self.client_id))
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
        if status in (b'301', b'302', b'303', b'307', b'308') and missing_ok and payload is None:
            target = urlsplit(redirect.decode(errors='replace'))
            # Follow redirects only to the same API origin and resource type.
            original = urlsplit(url)
            if (redirect_budget and target.scheme == 'https' and target.netloc == original.netloc
                    and re.fullmatch(r'/v(?:0/subjects|2/anime)/\d+/?', target.path)):
                return self.get(target.geturl(), missing_ok=True, redirect_budget=redirect_budget - 1)
            return None
        if status in (b'401', b'403') and host == 'api.myanimelist.net':
            raise RuntimeError(f'MyAnimeList HTTP {status.decode()}. Check the API application and MAL_CLIENT_ID.')
        if response.returncode and status in (b'', b'000', b'200'):
            raise RuntimeError(f'Direct curl request to {host} failed (curl code {response.returncode}).')
        if status != b'200':
            raise RuntimeError(f'{host} did not return HTTP 200 (status {status.decode(errors="replace")}).')
        return json.loads(body)


def ranked_bangumi(api):
    entries = {}
    payload = {'keyword': '', 'sort': 'rank', 'filter': {'type': [2], 'rank': ['>0', f'<={POOL_SIZE}']}}
    offset = 0
    expected = POOL_SIZE
    while offset < expected:
        query = urlencode({'limit': min(20, expected - offset), 'offset': offset})
        response = api.get(f'{BANGUMI}/search/subjects?{query}', payload=payload)
        page = response['data']
        expected = min(expected, response['total'])
        if not page:
            break
        entries.update((row['id'], row) for row in page)
        offset += len(page)
    if len(entries) != expected:
        raise RuntimeError(f'Bangumi returned {len(entries)} unique candidates, expected {expected}.')
    return entries


def ranked_mal(api):
    mal = {}
    offset = 0
    while offset < POOL_SIZE:
        query = urlencode({'ranking_type': 'all', 'limit': min(100, POOL_SIZE - offset),
                           'offset': offset, 'fields': MAL_FIELDS})
        page = api.get(f'{MAL}/anime/ranking?{query}')['data']
        if not page:
            break
        mal.update((result['node']['id'], result['node']) for result in page)
        offset += len(page)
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
    for index, item_id in enumerate(missing, start=1):
        row = api.get(url_pattern.format(item_id=item_id), missing_ok=True)
        if row and row.get('id') == item_id:
            entries[item_id] = row
        if index % 100 == 0:
            print(f'{source}: checked {index}/{len(missing)} additional IDs.', flush=True)


def update(client_id):
    api = Api(client_id)
    # One worker per rating site keeps each site's requests paced while overlapping network waits.
    with ThreadPoolExecutor(max_workers=2) as pool:
        bangumi_fetch = pool.submit(ranked_bangumi, api)
        mal_fetch = pool.submit(ranked_mal, api)
        mapping = unique_pairs(api.get(MAPPING))
        bangumi, mal = bangumi_fetch.result(), mal_fetch.result()
        bangumi_candidates, mal_candidates = len(bangumi), len(mal)
        pairs = [(left, right) for left, right in mapping if left in bangumi or right in mal]
        print(f'Candidates from verified ranking endpoints: Bangumi {bangumi_candidates}, MAL {mal_candidates}. '
              f'Mapped pairs: {len(pairs)}.', flush=True)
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
            'mapped_candidates': len(pairs), 'entries': entries}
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
    try:
        update(client_id)
    except (RuntimeError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(f'Update failed: {error}') from None
