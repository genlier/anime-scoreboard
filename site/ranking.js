const PAGE_SIZE = 40;
const countFormat = new Intl.NumberFormat('zh-CN');
const displayFormats = {tv: 'TV', movie: '剧场版', ova: 'OVA', ona: 'ONA', special: '特别篇', tv_special: 'TV 特别篇', music: '音乐', unknown: ''};

export function weightedScore(entry, weight) {
  return entry.bangumi_score * weight + entry.mal_score * (100 - weight);
}

function normalize(value) {
  return value.normalize('NFKC').toLocaleLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

export function selectEntries(entries, {query, year, order, weight}) {
  const byScore = (a, b) => b.score - a.score || a.entry.bangumi_id - b.entry.bangumi_id;
  const terms = normalize(query).split(' ').filter(Boolean);
  const ranked = entries.map(entry => ({entry, score: weightedScore(entry, weight)})).sort(byScore);
  ranked.forEach((item, index) => { item.rank = index + 1; });
  const matching = ranked.filter(({entry}) => {
    if (year && !entry.date.startsWith(year)) return false;
    const titles = normalize([entry.title, ...entry.aliases].join(' '));
    return terms.every(term => titles.includes(term));
  });
  if (order === 'oldest' || order === 'newest') {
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

function savedWeight() {
  try {
    const value = localStorage.getItem('anime-scoreboard.bangumi-weight');
    if (value !== null && /^\d{1,3}$/.test(value) && Number(value) <= 100) return Number(value);
  } catch { /* Storage may be disabled. */ }
  return 50;
}

async function init() {
  const element = id => document.getElementById(id);
  const query = element('query');
  const year = element('year');
  const order = element('order');
  const weight = element('weight');
  const message = element('message');
  const pagination = element('pagination');
  const rows = element('rows');
  const updated = element('updated');
  const table = element('table-wrap');
  const count = element('count');
  let page = 0;
  let entries = [];
  let state = '正在加载榜单。';
  weight.value = savedWeight();

  function render() {
    const ratio = Number(weight.value);
    element('bangumi-weight').textContent = `${ratio}%`;
    element('mal-weight').textContent = `${100 - ratio}%`;
    weight.setAttribute('aria-valuetext', `Bangumi ${ratio}%，MyAnimeList ${100 - ratio}%`);
    const filtered = selectEntries(entries, {query: query.value, year: year.value, order: order.value, weight: ratio});
    const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    page = Math.min(Math.max(0, page), pages - 1);
    count.textContent = entries.length ? `显示 ${filtered.length} / ${entries.length} 部` : '暂无榜单';
    table.hidden = filtered.length === 0;
    message.hidden = filtered.length > 0;
    message.textContent = entries.length ? '没有符合当前筛选条件的动画。' : state;
    rows.replaceChildren(...filtered.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map(row));
    pagination.hidden = pages < 2;
    element('page').textContent = `${page + 1} / ${pages}`;
    element('prev').disabled = page === 0;
    element('next').disabled = page === pages - 1;
  }

  function rerenderFirstPage() {
    page = 0;
    render();
  }

  function changeWeight() {
    try { localStorage.setItem('anime-scoreboard.bangumi-weight', weight.value); } catch { /* Storage may be disabled. */ }
    rerenderFirstPage();
  }

  query.addEventListener('input', rerenderFirstPage);
  year.addEventListener('change', rerenderFirstPage);
  order.addEventListener('change', rerenderFirstPage);
  weight.addEventListener('input', changeWeight);
  element('reset').addEventListener('click', () => { weight.value = 50; changeWeight(); });
  element('prev').addEventListener('click', () => { page--; render(); });
  element('next').addEventListener('click', () => { page++; render(); });
  render();

  try {
    const response = await fetch('./data.json', {cache: 'no-cache'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    entries = data.entries;
    const years = [...new Set(entries.map(entry => entry.date.slice(0, 4)).filter(Boolean))].sort().reverse();
    for (const value of years) year.append(new Option(value, value));
    if (data.generated_at) {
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
