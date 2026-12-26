const PAGE_SIZE = 40;
const countFormat = new Intl.NumberFormat('zh-CN');
const displayFormats = {tv: 'TV', movie: '剧场版', ova: 'OVA', ona: 'ONA', special: '特别篇', tv_special: 'TV 特别篇', music: '音乐', unknown: ''};

export function totalVotes(entry) {
  return entry.bangumi_votes + entry.mal_votes;
}

export function weightedScore(entry, weight, mode = 'custom') {
  if (mode === 'votes') {
    const {bangumi_score: bgm, mal_score: mal, bangumi_votes: bgmVotes, mal_votes: malVotes} = entry;
    return (bgm * bgmVotes + mal * malVotes) * 100 / (bgmVotes + malVotes);
  }
  return entry.bangumi_score * weight + entry.mal_score * (100 - weight);
}

function normalize(value) {
  return value.normalize('NFKC').toLocaleLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

function matchesDateRange(date, startDate, endDate) {
  if (!startDate && !endDate) return true;
  if (!date) return false;
  let earliest = date;
  let latest = date;
  if (date.length === 4) {
    earliest = `${date}-01-01`;
    latest = `${date}-12-31`;
  } else if (date.length === 7) {
    const [year, month] = date.split('-').map(Number);
    const lastDay = new Date(Date.UTC(year, month, 0)).getUTCDate();
    earliest = `${date}-01`;
    latest = `${date}-${lastDay}`;
  }
  return (!startDate || earliest >= startDate) && (!endDate || latest <= endDate);
}

export function compileQueryRegex(query) {
  const trimmed = query.trim();
  if (!trimmed) return {regex: null, error: null};
  try {
    return {regex: new RegExp(trimmed, 'iu'), error: null};
  } catch (error) {
    return {regex: null, error: error instanceof Error ? error.message : 'Invalid regex'};
  }
}

export function selectEntries(entries, {query, year, order, weight, mode, startDate, endDate,
  minVotes = 0, useRegex = false, nsfw = 'all', malGenreFilters = {}}) {
  const byScore = (a, b) => {
    if (Math.abs(b.score - a.score) > 1e-9) return b.score - a.score;
    if (Math.abs(b.voteScore - a.voteScore) > 1e-9) return b.voteScore - a.voteScore;
    if (b.totalVotes !== a.totalVotes) return b.totalVotes - a.totalVotes;
    return a.entry.bangumi_id - b.entry.bangumi_id;
  };
  const threshold = Math.max(0, Number(minVotes) || 0);
  let regex = null;
  if (useRegex && query.trim()) {
    const compiled = compileQueryRegex(query);
    if (compiled.error) return [];
    regex = compiled.regex;
  }
  const terms = useRegex ? [] : normalize(query).split(' ').filter(Boolean);
  const includedGenres = Object.keys(malGenreFilters).filter(name => malGenreFilters[name] === 'only');
  const excludedGenres = Object.keys(malGenreFilters).filter(name => malGenreFilters[name] === 'exclude');
  const eligible = threshold > 0
    ? entries.filter(entry => entry.bangumi_votes >= threshold && entry.mal_votes >= threshold)
    : entries;
  const ranked = eligible.map(entry => ({
    entry,
    score: weightedScore(entry, weight, mode),
    voteScore: weightedScore(entry, weight, 'votes'),
    totalVotes: totalVotes(entry),
  })).sort(byScore);
  ranked.forEach((item, index) => { item.rank = index + 1; });
  const matching = ranked.filter(({entry}) => {
    if (nsfw === 'only' && entry.bangumi_nsfw !== true) return false;
    if (nsfw === 'exclude' && entry.bangumi_nsfw !== false) return false;
    if (includedGenres.length || excludedGenres.length) {
      const genres = entry.mal_content_genres;
      if (!Array.isArray(genres)) return false;
      if (excludedGenres.some(name => genres.includes(name))) return false;
      if (includedGenres.length && !includedGenres.some(name => genres.includes(name))) return false;
    }
    if (year && !entry.date.startsWith(year)) return false;
    if (!matchesDateRange(entry.date, startDate, endDate)) return false;
    if (regex) {
      const names = [entry.title, ...entry.aliases];
      return names.some(name => regex.test(name));
    }
    if (!terms.length) return true;
    const titles = normalize([entry.title, ...entry.aliases].join(' '));
    return terms.every(term => titles.includes(term));
  });
  if (order === 'votes-desc' || order === 'votes-asc') {
    matching.sort((a, b) => {
      const diff = a.totalVotes - b.totalVotes;
      return (order === 'votes-desc' ? -diff : diff) || byScore(a, b);
    });
  } else if (order === 'oldest' || order === 'newest') {
    matching.sort((a, b) => {
      if (!a.entry.date || !b.entry.date) return Number(!a.entry.date) - Number(!b.entry.date) || byScore(a, b);
      const byDate = a.entry.date.localeCompare(b.entry.date);
      return (order === 'newest' ? -byDate : byDate) || byScore(a, b);
    });
  }
  return matching;
}

function scoreLabel(value) {
  return (value / 10000).toFixed(4).replace(/(\.\d{2}\d*?)0+$/, '$1');
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function ratingCell(score, votes, href) {
  const cell = node('td', undefined, 'rating');
  const link = node('a', (score / 100).toFixed(2));
  link.href = href;
  cell.append(link, node('small', `${countFormat.format(votes)} 人`));
  return cell;
}

function row({entry, score, rank}) {
  const title = node('td');
  title.append(node('div', entry.title, 'title'));
  const format = displayFormats[entry.format] ?? '';
  title.append(node('small', [entry.date || '播出日期未知', format].filter(Boolean).join(' · ')));
  const tr = node('tr');
  tr.append(node('td', rank, 'rank'), title,
    ratingCell(entry.bangumi_score, entry.bangumi_votes, `https://bgm.tv/subject/${entry.bangumi_id}`),
    ratingCell(entry.mal_score, entry.mal_votes, `https://myanimelist.net/anime/${entry.mal_id}`),
    node('td', scoreLabel(score), 'rating combined'));
  return tr;
}

function readPreference(key) {
  try { return localStorage.getItem(`anime-scoreboard.${key}`); } catch { return null; }
}

function savePreference(key, value) {
  try { localStorage.setItem(`anime-scoreboard.${key}`, value); } catch { /* Storage may be disabled. */ }
}

async function init() {
  const element = id => document.getElementById(id);
  const query = element('query');
  const regexToggle = element('regex-toggle');
  const year = element('year');
  const nsfw = element('bangumi-nsfw');
  const genreSelectors = [...document.querySelectorAll('[data-mal-genre]')];
  const order = element('order');
  const startDate = element('start-date');
  const endDate = element('end-date');
  const minVotes = element('min-votes');
  const presetButtons = [...document.querySelectorAll('[data-min-votes]')];
  const weight = element('weight');
  const mode = element('weight-mode');
  const message = element('message');
  const pagination = element('pagination');
  const jumpForm = element('jump-form');
  const jumpPage = element('jump-page');
  const rows = element('rows');
  const updated = element('updated');
  const table = element('table-wrap');
  const count = element('count');
  let page = 0;
  let totalPages = 1;
  let entries = [];
  let state = '正在加载榜单。';
  const storedWeight = readPreference('bangumi-weight');
  weight.value = /^\d{1,3}$/.test(storedWeight) && Number(storedWeight) <= 100 ? storedWeight : 50;
  mode.value = readPreference('weight-mode') === 'votes' ? 'votes' : 'custom';
  const storedMinVotes = readPreference('min-votes');
  minVotes.value = /^\d+$/.test(storedMinVotes) ? storedMinVotes : '0';
  let useRegex = readPreference('query-regex') === 'true';

  function currentMinVotes() {
    const parsed = Number.parseInt(minVotes.value, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  }

  function render() {
    const ratio = Number(weight.value);
    const threshold = currentMinVotes();
    regexToggle.setAttribute('aria-pressed', String(useRegex));
    query.placeholder = useRegex ? '输入正则表达式（如 ^猎人$|海贼王）' : '输入中文、日文或英文片名';
    element('bangumi-weight').textContent = `${ratio}%`;
    element('mal-weight').textContent = `${100 - ratio}%`;
    weight.setAttribute('aria-valuetext', `Bangumi ${ratio}%，MyAnimeList ${100 - ratio}%`);
    element('custom-weight').hidden = mode.value === 'votes';
    element('vote-description').hidden = mode.value !== 'votes';
    for (const button of presetButtons) {
      button.setAttribute('aria-pressed', String(Number(button.dataset.minVotes) === threshold));
    }
    const invalidRange = Boolean(startDate.value && endDate.value && startDate.value > endDate.value);
    endDate.setAttribute('aria-invalid', String(invalidRange));
    const regexCheck = useRegex ? compileQueryRegex(query.value) : {regex: null, error: null};
    const invalidRegex = Boolean(regexCheck.error);
    query.setAttribute('aria-invalid', String(invalidRegex));
    const filtered = (invalidRange || invalidRegex) ? [] : selectEntries(entries, {
      query: query.value, year: year.value, order: order.value, weight: ratio, mode: mode.value,
      startDate: startDate.value, endDate: endDate.value, minVotes: threshold, useRegex, nsfw: nsfw.value,
      malGenreFilters: Object.fromEntries(genreSelectors.map(select => [select.dataset.malGenre, select.value]))
    });
    totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    page = Math.min(Math.max(0, page), totalPages - 1);
    const thresholdNote = threshold > 0 ? ` · 每站不少于 ${countFormat.format(threshold)} 人` : '';
    count.textContent = entries.length ? `显示 ${countFormat.format(filtered.length)} / ${countFormat.format(entries.length)} 部${thresholdNote}` : '暂无榜单';
    table.hidden = filtered.length === 0;
    message.hidden = filtered.length > 0;
    message.textContent = invalidRegex ? '正则表达式语法无效，请检查括号或转义字符。' :
      invalidRange ? '结束日期不能早于起始日期。' :
      (entries.length ? '没有符合当前筛选条件的动画。' : state);
    rows.replaceChildren(...filtered.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map(row));
    pagination.hidden = totalPages < 2;
    element('page').textContent = `${page + 1} / ${totalPages}`;
    element('first').disabled = page === 0;
    element('prev').disabled = page === 0;
    element('next').disabled = page === totalPages - 1;
    element('last').disabled = page === totalPages - 1;
    jumpPage.max = String(totalPages);
    jumpPage.placeholder = String(page + 1);
  }

  function goToPage(targetPage) {
    const clamped = Math.min(Math.max(0, targetPage), totalPages - 1);
    if (clamped === page) return;
    page = clamped;
    render();
    const heading = document.querySelector('.section-heading');
    if (heading && heading.getBoundingClientRect().top < 0) {
      heading.scrollIntoView({behavior: 'smooth', block: 'start'});
    }
  }

  function rerenderFirstPage() {
    page = 0;
    render();
  }

  function changeWeight() {
    savePreference('bangumi-weight', weight.value);
    rerenderFirstPage();
  }

  function changeMinVotes() {
    savePreference('min-votes', String(currentMinVotes()));
    rerenderFirstPage();
  }

  query.addEventListener('input', rerenderFirstPage);
  regexToggle.addEventListener('click', () => {
    useRegex = !useRegex;
    savePreference('query-regex', String(useRegex));
    rerenderFirstPage();
  });
  year.addEventListener('change', rerenderFirstPage);
  nsfw.addEventListener('change', rerenderFirstPage);
  for (const select of genreSelectors) select.addEventListener('change', rerenderFirstPage);
  startDate.addEventListener('input', rerenderFirstPage);
  endDate.addEventListener('input', rerenderFirstPage);
  minVotes.addEventListener('input', changeMinVotes);
  for (const button of presetButtons) {
    button.addEventListener('click', () => {
      minVotes.value = button.dataset.minVotes;
      changeMinVotes();
    });
  }
  order.addEventListener('change', rerenderFirstPage);
  mode.addEventListener('change', () => { savePreference('weight-mode', mode.value); rerenderFirstPage(); });
  weight.addEventListener('input', changeWeight);
  element('reset').addEventListener('click', () => { weight.value = 50; changeWeight(); });
  element('first').addEventListener('click', () => goToPage(0));
  element('prev').addEventListener('click', () => goToPage(page - 1));
  element('next').addEventListener('click', () => goToPage(page + 1));
  element('last').addEventListener('click', () => goToPage(totalPages - 1));
  jumpForm.addEventListener('submit', event => {
    event.preventDefault();
    const target = Number.parseInt(jumpPage.value, 10);
    if (!Number.isFinite(target)) return;
    jumpPage.value = '';
    goToPage(target - 1);
  });
  render();

  try {
    const response = await fetch('./data.json', {cache: 'no-cache'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    entries = data.entries;
    nsfw.disabled = !entries.some(entry => typeof entry.bangumi_nsfw === 'boolean');
    const hasMalGenres = entries.some(entry => Array.isArray(entry.mal_content_genres));
    for (const select of genreSelectors) select.disabled = !hasMalGenres;
    element('candidate-limit').textContent = countFormat.format(data.candidate_limit);
    const years = [...new Set(entries.map(entry => entry.date.slice(0, 4)).filter(Boolean))].sort().reverse();
    for (const value of years) year.append(new Option(value, value));
    if (data.generated_at) {
      const coverage = element('candidate-coverage');
      const scope = data.includes_nsfw ? '（含 R18）' : '';
      coverage.textContent = `接口返回的候选：Bangumi ${countFormat.format(data.bangumi_candidates)} 部${scope}，MyAnimeList ${countFormat.format(data.mal_candidates)} 部。`;
      coverage.hidden = false;
      updated.dateTime = data.generated_at;
      updated.textContent = new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short'}).format(new Date(data.generated_at));
    } else {
      updated.textContent = '等待首次更新';
      state = '首次更新完成后，这里会显示两站均有评分的动画。';
    }
  } catch {
    updated.textContent = '读取失败';
    state = '榜单数据暂时无法加载。请稍后刷新页面。';
  }
  render();
}

if (typeof document !== 'undefined') init();
