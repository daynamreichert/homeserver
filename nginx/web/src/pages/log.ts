import '../styles/log.css';
import type { ApiError, LogEntry, LogsPayload, Pagination } from '../lib/types';

const apiBase = `${window.location.protocol}//${window.location.hostname}:8085`;

function byId<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) {
    throw new Error(`Missing required element #${id}`);
  }
  return el as T;
}

const listEl = byId<HTMLElement>('log-list');
const filtersEl = byId<HTMLElement>('category-filters');
const dateFromEl = byId<HTMLInputElement>('filter-date-from');
const dateToEl = byId<HTMLInputElement>('filter-date-to');
const clearDatesBtn = byId<HTMLButtonElement>('clear-date-filters');
const summaryEl = byId<HTMLElement>('results-summary');
const paginationEl = byId<HTMLElement>('pagination');
const formEl = byId<HTMLFormElement>('log-form');
const titleEl = byId<HTMLInputElement>('log-title');
const badgeSelectEl = byId<HTMLSelectElement>('log-badge');
const badgeCustomEl = byId<HTMLInputElement>('log-badge-custom');
const authorEl = byId<HTMLInputElement>('log-author');
const statusEl = byId<HTMLElement>('form-status');
const submitBtn = byId<HTMLButtonElement>('submit-btn');
const messageEl = byId<HTMLTextAreaElement>('log-message');
const previewEl = byId<HTMLElement>('md-preview');
const tabWriteBtn = byId<HTMLButtonElement>('tab-write');
const tabPreviewBtn = byId<HTMLButtonElement>('tab-preview');

let allEntries: LogEntry[] = [];
let allCategories: string[] = [];
let includedCategories: string[] = [];
let excludedCategories: string[] = [];
let dateFrom = '';
let dateTo = '';
let currentPage = 1;
let pageSize = 10;
let pagination: Pagination = { page: 1, page_size: 10, total: 0, total_pages: 0, total_all: 0 };
let currentVersion = '';
let isCheckingUpdates = false;
let loadSeq = 0;
const copyTimers = new WeakMap<HTMLButtonElement, number>();

function categoryIndex(list: string[], cat: string): number {
  const lowered = cat.toLowerCase();
  return list.findIndex((c) => c.toLowerCase() === lowered);
}

function removeCategory(list: string[], cat: string): void {
  const idx = categoryIndex(list, cat);
  if (idx !== -1) list.splice(idx, 1);
}

function hasCategoryFilter(): boolean {
  return includedCategories.length > 0 || excludedCategories.length > 0;
}

badgeSelectEl.addEventListener('change', () => {
  const isCustom = badgeSelectEl.value === '__custom__';
  badgeCustomEl.style.display = isCustom ? 'block' : 'none';
  if (isCustom) {
    badgeCustomEl.focus();
  } else {
    badgeCustomEl.value = '';
  }
});

function renderCategorySelect(categories: string[]): void {
  const prev = badgeSelectEl.value;
  badgeSelectEl.replaceChildren();

  for (const cat of categories) {
    const opt = document.createElement('option');
    opt.value = cat;
    opt.textContent = cat;
    badgeSelectEl.appendChild(opt);
  }

  const customOpt = document.createElement('option');
  customOpt.value = '__custom__';
  customOpt.textContent = '+ Custom...';
  badgeSelectEl.appendChild(customOpt);

  if (prev && (prev === '__custom__' || categories.includes(prev))) {
    badgeSelectEl.value = prev;
  }
}

function renderFilters(categories: string[]): void {
  filtersEl.replaceChildren();

  const allBtn = document.createElement('button');
  allBtn.type = 'button';
  allBtn.className = `filter-pill${!hasCategoryFilter() ? ' active' : ''}`;
  allBtn.textContent = 'All';
  allBtn.addEventListener('click', () => {
    includedCategories = [];
    excludedCategories = [];
    currentPage = 1;
    renderFilters(allCategories);
    void loadEntries();
  });
  filtersEl.appendChild(allBtn);

  for (const cat of categories) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const isIncluded = categoryIndex(includedCategories, cat) !== -1;
    const isExcluded = categoryIndex(excludedCategories, cat) !== -1;
    btn.className =
      'filter-pill' +
      (isIncluded ? ' active' : '') +
      (isExcluded ? ' exclude' : '');
    btn.textContent = cat;
    btn.setAttribute('aria-pressed', String(isIncluded || isExcluded));
    btn.title = isIncluded
      ? `Including ${cat} \u2014 click to exclude`
      : isExcluded
        ? `Excluding ${cat} \u2014 click to clear`
        : `Click to include ${cat}`;
    btn.addEventListener('click', () => {
      if (isIncluded) {
        removeCategory(includedCategories, cat);
        removeCategory(excludedCategories, cat);
        excludedCategories.push(cat);
      } else if (isExcluded) {
        removeCategory(excludedCategories, cat);
      } else {
        removeCategory(excludedCategories, cat);
        includedCategories.push(cat);
      }
      currentPage = 1;
      renderFilters(allCategories);
      void loadEntries();
    });
    filtersEl.appendChild(btn);
  }
}

function syncState(data: LogsPayload): void {
  allEntries = Array.isArray(data.entries) ? data.entries : [];
  if (Array.isArray(data.categories)) {
    allCategories = data.categories;
  }
  if (typeof data.version === 'string') {
    currentVersion = data.version;
  }
  if (data.pagination && typeof data.pagination === 'object') {
    pagination = {
      ...pagination,
      ...data.pagination,
    };
    if (typeof pagination.page === 'number') currentPage = pagination.page;
    if (typeof pagination.page_size === 'number') pageSize = pagination.page_size;
  }
  const categoryExists = (c: string): boolean =>
    allCategories.some((cat) => cat.toLowerCase() === c.toLowerCase());
  includedCategories = includedCategories.filter(categoryExists);
  excludedCategories = excludedCategories.filter(categoryExists);
  renderCategorySelect(allCategories);
  renderFilters(allCategories);
  renderEntries(allEntries, pagination);
}

function showWriteTab(): void {
  tabWriteBtn.classList.add('active');
  tabPreviewBtn.classList.remove('active');
  messageEl.style.display = 'block';
  previewEl.style.display = 'none';
}

async function showPreviewTab(): Promise<void> {
  tabPreviewBtn.classList.add('active');
  tabWriteBtn.classList.remove('active');
  messageEl.style.display = 'none';
  previewEl.style.display = 'block';
  const raw = messageEl.value;
  if (!raw.trim()) {
    previewEl.textContent = 'Nothing to preview.';
    return;
  }
  previewEl.textContent = 'Rendering preview...';
  try {
    const res = await fetch(`${apiBase}/api/preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: raw }),
    });
    const data = (await res.json()) as { html?: string };
    previewEl.innerHTML = res.ok && data.html ? data.html : 'Preview unavailable.';
  } catch {
    previewEl.textContent = 'Could not reach log API on port 8085.';
  }
}

tabWriteBtn.addEventListener('click', showWriteTab);
tabPreviewBtn.addEventListener('click', () => void showPreviewTab());

function setStatus(msg: string, kind: string): void {
  statusEl.textContent = msg;
  statusEl.className = 'status-text' + (kind ? ` ${kind}` : '');
}

function renderPagination(pg: Pagination | undefined): void {
  paginationEl.replaceChildren();
  if (!pg || !pg.total) return;
  const totalPages = Math.max(1, pg.total_pages || 1);
  const current = pg.page || 1;

  const prevBtn = document.createElement('button');
  prevBtn.type = 'button';
  prevBtn.className = 'page-btn';
  prevBtn.textContent = '\u2190 Prev';
  prevBtn.disabled = current <= 1;
  prevBtn.addEventListener('click', () => {
    if (current > 1) {
      currentPage = current - 1;
      void loadEntries();
    }
  });
  paginationEl.appendChild(prevBtn);

  const info = document.createElement('span');
  info.className = 'page-info';
  info.textContent = `Page ${current} of ${totalPages}`;
  paginationEl.appendChild(info);

  const nextBtn = document.createElement('button');
  nextBtn.type = 'button';
  nextBtn.className = 'page-btn';
  nextBtn.textContent = 'Next \u2192';
  nextBtn.disabled = current >= totalPages;
  nextBtn.addEventListener('click', () => {
    if (current < totalPages) {
      currentPage = current + 1;
      void loadEntries();
    }
  });
  paginationEl.appendChild(nextBtn);

  const sizeLabel = document.createElement('label');
  sizeLabel.className = 'page-size';
  sizeLabel.textContent = 'Per page ';
  const sizeSelect = document.createElement('select');
  for (const size of [10, 25, 50, 100]) {
    const opt = document.createElement('option');
    opt.value = String(size);
    opt.textContent = String(size);
    opt.selected = size === (pg.page_size || pageSize);
    sizeSelect.appendChild(opt);
  }
  sizeSelect.addEventListener('change', () => {
    pageSize = parseInt(sizeSelect.value, 10) || 10;
    currentPage = 1;
    void loadEntries();
  });
  sizeLabel.appendChild(sizeSelect);
  paginationEl.appendChild(sizeLabel);
}

function renderEntries(entries: LogEntry[], pg: Pagination | undefined): void {
  const totalCount = pg && typeof pg.total === 'number' ? pg.total : entries.length;
  const totalAll = pg && typeof pg.total_all === 'number' ? pg.total_all : entries.length;
  const page = pg && pg.page ? pg.page : 1;
  const size = pg && pg.page_size ? pg.page_size : pageSize;
  const hasFilters = Boolean(hasCategoryFilter() || dateFrom || dateTo);

  if (totalCount === 0) {
    summaryEl.textContent = totalAll === 0
      ? 'No log entries yet.'
      : 'No entries match the current filters.';
  } else {
    const start = (page - 1) * size;
    const end = start + entries.length;
    summaryEl.textContent =
      `Showing ${start + 1}\u2013${end} of ${totalCount}` +
      (totalCount === 1 ? ' entry' : ' entries') +
      (hasFilters ? ` (filtered from ${totalAll})` : '');
  }

  listEl.replaceChildren();
  if (entries.length === 0) {
    const empty = document.createElement('p');
    empty.style.textAlign = 'center';
    empty.style.color = 'var(--text-secondary)';
    empty.textContent = hasFilters
      ? 'No entries match the current filters.'
      : 'No log entries yet.';
    listEl.appendChild(empty);
    renderPagination(pg);
    return;
  }

  for (const entry of entries) {
    const article = document.createElement('article');
    article.className = 'log-card';

    const meta = document.createElement('div');
    meta.className = 'log-meta';

    const metaLeft = document.createElement('div');
    metaLeft.className = 'log-meta-left';

    const dateSpan = document.createElement('span');
    dateSpan.className = 'log-date';
    dateSpan.textContent = entry.timestamp || '';
    metaLeft.appendChild(dateSpan);

    if (entry.author) {
      const authorSpan = document.createElement('span');
      authorSpan.className = 'log-author';
      authorSpan.textContent = `by ${entry.author}`;
      metaLeft.appendChild(authorSpan);
    }

    const metaRight = document.createElement('div');
    metaRight.className = 'log-meta-right';

    const badgeSpan = document.createElement('span');
    badgeSpan.className = 'badge';
    badgeSpan.textContent = entry.badge || 'Note';
    metaRight.appendChild(badgeSpan);

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'copy-btn';
    copyBtn.title = 'Copy markdown';
    copyBtn.setAttribute('aria-label', 'Copy markdown');
    copyBtn.dataset.md = entry.message || '';
    copyBtn.textContent = 'Copy MD';
    metaRight.appendChild(copyBtn);

    if (entry.id) {
      const id = entry.id;
      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'delete-btn';
      delBtn.title = 'Delete entry';
      delBtn.textContent = '\u00d7';
      delBtn.addEventListener('click', () => {
        void deleteEntry(id);
      });
      metaRight.appendChild(delBtn);
    }

    meta.appendChild(metaLeft);
    meta.appendChild(metaRight);

    const h2 = document.createElement('h2');
    h2.textContent = entry.title || '';

    const bodyDiv = document.createElement('div');
    bodyDiv.className = 'log-body';
    if (typeof entry.message_html === 'string') {
      bodyDiv.innerHTML = entry.message_html;
    } else {
      const fallbackP = document.createElement('p');
      fallbackP.textContent = entry.message || '';
      bodyDiv.appendChild(fallbackP);
    }

    article.appendChild(meta);
    article.appendChild(h2);
    article.appendChild(bodyDiv);
    listEl.appendChild(article);
  }
  renderPagination(pg);
}

function onDateFilterChange(): void {
  dateFrom = dateFromEl.value || '';
  dateTo = dateToEl.value || '';
  currentPage = 1;
  void loadEntries();
}

dateFromEl.addEventListener('change', onDateFilterChange);
dateToEl.addEventListener('change', onDateFilterChange);
clearDatesBtn.addEventListener('click', () => {
  dateFromEl.value = '';
  dateToEl.value = '';
  onDateFilterChange();
});

function buildLogQuery(): string {
  const params = new URLSearchParams();
  params.set('page', String(currentPage));
  params.set('page_size', String(pageSize));
  for (const cat of includedCategories) params.append('include', cat);
  for (const cat of excludedCategories) params.append('exclude', cat);
  if (dateFrom) params.set('from', dateFrom);
  if (dateTo) params.set('to', dateTo);
  return params.toString();
}

async function loadEntries(): Promise<void> {
  const seq = ++loadSeq;
  try {
    const res = await fetch(`${apiBase}/api/logs?${buildLogQuery()}`, { cache: 'no-store' });
    if (!res.ok || seq !== loadSeq) return;
    const data = (await res.json()) as LogsPayload;
    if (seq !== loadSeq) return;
    syncState(data);
  } catch {
    // Keep current entries if API is temporarily unreachable
  }
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback
    }
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand('copy');
  } catch {
    copied = false;
  }
  document.body.removeChild(textarea);
  return copied;
}

listEl.addEventListener('click', async (e) => {
  const target = e.target as Element | null;
  const btn = target?.closest<HTMLButtonElement>('.copy-btn');
  if (!btn) return;
  const md = btn.dataset.md || '';
  const ok = await copyTextToClipboard(md);
  const existingTimer = copyTimers.get(btn);
  if (existingTimer !== undefined) {
    clearTimeout(existingTimer);
  }
  if (ok) {
    btn.textContent = 'Copied!';
    btn.classList.add('copied');
  } else {
    btn.textContent = 'Failed';
    btn.classList.remove('copied');
  }
  const timer = window.setTimeout(() => {
    btn.textContent = 'Copy MD';
    btn.classList.remove('copied');
    copyTimers.delete(btn);
  }, 1500);
  copyTimers.set(btn, timer);
});

async function deleteEntry(id: string): Promise<void> {
  if (!window.confirm('Delete this log entry?')) return;
  try {
    const res = await fetch(`${apiBase}/api/logs/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
    const data = (await res.json()) as ApiError;
    if (!res.ok) {
      setStatus(data.error || 'Failed to delete entry.', 'err');
      return;
    }
    await loadEntries();
    setStatus('Entry deleted.', 'ok');
  } catch {
    setStatus('Could not reach log API on port 8085.', 'err');
  }
}

formEl.addEventListener('submit', async (e) => {
  e.preventDefault();
  const title = titleEl.value.trim();
  const badge = badgeSelectEl.value === '__custom__'
    ? badgeCustomEl.value.trim()
    : badgeSelectEl.value;
  const author = authorEl.value.trim();
  const message = messageEl.value.trim();

  if (!title || !message) {
    setStatus('Title and details are required.', 'err');
    return;
  }
  if (!badge) {
    setStatus('Please enter a custom category.', 'err');
    badgeCustomEl.focus();
    return;
  }

  submitBtn.disabled = true;
  setStatus('Posting...', '');

  try {
    const res = await fetch(`${apiBase}/api/logs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, badge, author, message }),
    });
    const data = (await res.json()) as ApiError;
    if (!res.ok) {
      setStatus(data.error || 'Failed to post entry.', 'err');
      return;
    }
    currentPage = 1;
    await loadEntries();
    formEl.reset();
    badgeCustomEl.style.display = 'none';
    showWriteTab();
    setStatus('Log entry added.', 'ok');
  } catch {
    setStatus('Could not reach log API on port 8085.', 'err');
  } finally {
    submitBtn.disabled = false;
  }
});

async function checkForUpdates(): Promise<void> {
  if (isCheckingUpdates || document.visibilityState === 'hidden') return;
  isCheckingUpdates = true;
  try {
    const res = await fetch(`${apiBase}/api/version`, { cache: 'no-store' });
    if (!res.ok) return;
    const data = (await res.json()) as { version?: string };
    if (data.version && data.version !== currentVersion) {
      await loadEntries();
    }
  } catch {
    // Ignore transient network errors during background polling
  } finally {
    isCheckingUpdates = false;
  }
}

void loadEntries();
window.setInterval(() => void checkForUpdates(), 3000);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    void checkForUpdates();
  }
});
window.addEventListener('focus', () => void checkForUpdates());
