import '../styles/log.css';
import type { ApiError, LogEntry, LogsPayload, LogQueryState, LogSortField, LogSortOrder, Pagination } from '../lib/types';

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
const dateErrorEl = byId<HTMLElement>('date-filter-error');
const datePresetBtns = Array.from(
  document.querySelectorAll<HTMLButtonElement>('.date-preset-btn'),
);
const searchEl = byId<HTMLInputElement>('filter-search');
const clearSearchBtn = byId<HTMLButtonElement>('clear-search');
const promptIdEl = byId<HTMLInputElement>('filter-prompt-id');
const clearPromptIdBtn = byId<HTMLButtonElement>('clear-prompt-id');
const sortByEl = byId<HTMLSelectElement>('filter-sort');
const sortOrderBtn = byId<HTMLButtonElement>('sort-order-toggle');
const downloadCsvBtn = byId<HTMLButtonElement>('download-csv');
const summaryEl = byId<HTMLElement>('results-summary');
const paginationEl = byId<HTMLElement>('pagination');
const statusEl = byId<HTMLElement>('action-status');
const loadStatusEl = byId<HTMLElement>('load-status');
const loadSpinnerEl = byId<HTMLElement>('load-spinner');
const loadMessageEl = byId<HTMLElement>('load-message');
const retryLoadBtn = byId<HTMLButtonElement>('retry-load');

const pageSizeOptions = [10, 25, 50, 100];
const defaultPageSize = 10;
const sortFields: LogSortField[] = ['created', 'badge', 'author'];
const defaultSortField: LogSortField = 'created';
const defaultSortOrder: LogSortOrder = 'desc';

let allEntries: LogEntry[] = [];
let allCategories: string[] = [];
const initialQueryState = readQueryStateFromUrl();
let includedCategories: string[] = [...initialQueryState.includedCategories];
let excludedCategories: string[] = [...initialQueryState.excludedCategories];
let dateFrom = initialQueryState.dateFrom;
let dateTo = initialQueryState.dateTo;
let searchQuery = initialQueryState.searchQuery;
let promptId = initialQueryState.promptId;
let sortField = initialQueryState.sortField;
let sortOrder = initialQueryState.sortOrder;
let searchTimer: number | undefined;
let promptTimer: number | undefined;
let dateTimer: number | undefined;
let currentPage = initialQueryState.currentPage;
let pageSize = initialQueryState.pageSize;
dateFromEl.value = dateFrom;
dateToEl.value = dateTo;
searchEl.value = searchQuery;
promptIdEl.value = promptId;
updateDatePresetStates();
updateSortControls();
let pagination: Pagination = { page: 1, page_size: 10, total: 0, total_pages: 0, total_all: 0 };
let currentVersion = '';
let isCheckingUpdates = false;
let isLoading = false;
let isDownloadingCsv = false;
let retryTimer: number | undefined;
let loadSeq = 0;
const retryDelayMs = 5000;
const copyTimers = new WeakMap<HTMLButtonElement, number>();

function categoryIndex(list: string[], cat: string): number {
  const lowered = cat.toLowerCase();
  return list.findIndex((c) => c.toLowerCase() === lowered);
}

function removeCategory(list: string[], cat: string): void {
  const idx = categoryIndex(list, cat);
  if (idx !== -1) list.splice(idx, 1);
}

function uniqueCategories(values: string[]): string[] {
  const result: string[] = [];
  for (const raw of values) {
    const cat = raw.trim();
    if (cat && categoryIndex(result, cat) === -1) {
      result.push(cat);
    }
  }
  return result;
}

function parseDateParam(value: string | null): string {
  if (!value) return '';
  const trimmed = value.trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) return '';
  const parsed = new Date(`${trimmed}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime())) return '';
  if (parsed.toISOString().slice(0, 10) !== trimmed) return '';
  return trimmed;
}

function parsePositiveInt(value: string | null, fallback: number): number {
  if (!value || !/^\d+$/.test(value.trim())) return fallback;
  const parsed = parseInt(value.trim(), 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : fallback;
}

function parsePromptId(value: string | null): string {
  return (value || '').trim().slice(0, 64);
}

function parseSortField(value: string | null): LogSortField {
  const raw = (value || '').trim().toLowerCase();
  return (sortFields as string[]).includes(raw) ? (raw as LogSortField) : defaultSortField;
}

function parseSortOrder(value: string | null): LogSortOrder {
  const raw = (value || '').trim().toLowerCase();
  return raw === 'asc' || raw === 'desc' ? raw : defaultSortOrder;
}

function updateSortControls(): void {
  sortByEl.value = sortField;
  const descending = sortOrder === 'desc';
  sortOrderBtn.textContent = descending ? 'Descending \u2193' : 'Ascending \u2191';
  const label =
    `Sort order: ${descending ? 'descending' : 'ascending'}. ` +
    `Click to sort ${descending ? 'ascending' : 'descending'}.`;
  sortOrderBtn.setAttribute('aria-label', label);
  sortOrderBtn.title = label;
}

function readQueryStateFromUrl(): LogQueryState {
  const params = new URLSearchParams(window.location.search);
  const included = uniqueCategories(params.getAll('include'));
  const excluded = uniqueCategories(params.getAll('exclude')).filter(
    (cat) => categoryIndex(included, cat) === -1,
  );
  const rawPageSize = params.get('page_size');
  const parsedPageSize = parsePositiveInt(rawPageSize, defaultPageSize);
  return {
    includedCategories: included,
    excludedCategories: excluded,
    dateFrom: parseDateParam(params.get('from')),
    dateTo: parseDateParam(params.get('to')),
    searchQuery: (params.get('q') || '').trim(),
    promptId: parsePromptId(params.get('prompt_id')),
    sortField: parseSortField(params.get('sort')),
    sortOrder: parseSortOrder(params.get('order')),
    currentPage: parsePositiveInt(params.get('page'), 1),
    pageSize: pageSizeOptions.includes(parsedPageSize) ? parsedPageSize : defaultPageSize,
  };
}

function getQueryState(): LogQueryState {
  return {
    includedCategories: [...includedCategories],
    excludedCategories: [...excludedCategories],
    dateFrom,
    dateTo,
    searchQuery,
    promptId,
    sortField,
    sortOrder,
    currentPage,
    pageSize,
  };
}

function serializeQueryState(state: LogQueryState): string {
  const params = new URLSearchParams();
  for (const cat of state.includedCategories) params.append('include', cat);
  for (const cat of state.excludedCategories) params.append('exclude', cat);
  if (state.dateFrom) params.set('from', state.dateFrom);
  if (state.dateTo) params.set('to', state.dateTo);
  if (state.searchQuery) params.set('q', state.searchQuery);
  if (state.promptId) params.set('prompt_id', state.promptId);
  if (state.sortField !== defaultSortField) params.set('sort', state.sortField);
  if (state.sortOrder !== defaultSortOrder) params.set('order', state.sortOrder);
  params.set('page', String(state.currentPage));
  params.set('page_size', String(state.pageSize));
  return params.toString();
}

function updateUrl(mode: 'push' | 'replace'): void {
  const query = serializeQueryState(getQueryState());
  const next = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (next === current) return;
  if (mode === 'push') {
    window.history.pushState(null, '', next);
  } else {
    window.history.replaceState(null, '', next);
  }
}

function applyQueryState(state: LogQueryState): void {
  includedCategories = [...state.includedCategories];
  excludedCategories = [...state.excludedCategories];
  dateFrom = state.dateFrom;
  dateTo = state.dateTo;
  searchQuery = state.searchQuery;
  promptId = state.promptId;
  sortField = state.sortField;
  sortOrder = state.sortOrder;
  currentPage = state.currentPage;
  pageSize = state.pageSize;
  dateFromEl.value = dateFrom;
  dateToEl.value = dateTo;
  searchEl.value = searchQuery;
  promptIdEl.value = promptId;
  setDateFilterError('');
  updateDatePresetStates();
  updateSortControls();
  if (allCategories.length > 0) {
    renderFilters(allCategories);
  }
}

function hasCategoryFilter(): boolean {
  return includedCategories.length > 0 || excludedCategories.length > 0;
}

const categoryToneAliases: Record<string, string> = {
  maintenance: 'green',
  incident: 'red',
  update: 'amber',
  note: 'blue',
  setup: 'violet',
  test: 'pink',
  upload: 'cyan',
  warning: 'amber',
  error: 'red',
  backup: 'green',
  deploy: 'violet',
};
const categoryTonePalette = ['green', 'red', 'amber', 'blue', 'violet', 'pink', 'cyan'];

function categoryTone(cat: string): string {
  const key = cat.trim().toLowerCase();
  if (key in categoryToneAliases) return categoryToneAliases[key];
  for (const word of key.split(/[^a-z0-9]+/)) {
    if (word in categoryToneAliases) return categoryToneAliases[word];
  }
  let hash = 0;
  for (let i = 0; i < key.length; i += 1) {
    hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
  }
  return categoryTonePalette[hash % categoryTonePalette.length];
}

function renderFilters(categories: string[]): void {
  filtersEl.replaceChildren();

  const allBtn = document.createElement('button');
  allBtn.type = 'button';
  allBtn.className = `filter-pill${!hasCategoryFilter() ? ' active' : ''}`;
  allBtn.textContent = 'All';
  allBtn.disabled = isLoading;
  allBtn.addEventListener('click', () => {
    includedCategories = [];
    excludedCategories = [];
    currentPage = 1;
    updateUrl('push');
    renderFilters(allCategories);
    void loadEntries();
  });
  filtersEl.appendChild(allBtn);

  for (const cat of categories) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const isIncluded = categoryIndex(includedCategories, cat) !== -1;
    const isExcluded = categoryIndex(excludedCategories, cat) !== -1;
    btn.dataset.tone = categoryTone(cat);
    btn.className =
      'filter-pill' +
      (isIncluded ? ' active' : '') +
      (isExcluded ? ' exclude' : '');
    if (isIncluded || isExcluded) {
      const marker = document.createElement('span');
      marker.className = 'filter-state-icon';
      marker.setAttribute('aria-hidden', 'true');
      marker.textContent = isIncluded ? '\u2713' : '\u2715';
      btn.appendChild(marker);
    }
    const label = document.createElement('span');
    label.className = 'filter-pill-label';
    label.textContent = cat;
    btn.appendChild(label);
    btn.disabled = isLoading;
    btn.setAttribute('aria-pressed', String(isIncluded || isExcluded));
    btn.setAttribute(
      'aria-label',
      isIncluded
        ? `Category ${cat}: included. Click to exclude.`
        : isExcluded
          ? `Category ${cat}: excluded. Click to clear.`
          : `Category ${cat}: not filtered. Click to include.`,
    );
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
      updateUrl('push');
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
  renderFilters(allCategories);
  renderEntries(allEntries, pagination);
}

function setStatus(msg: string, kind: string): void {
  statusEl.textContent = msg;
  statusEl.className = 'status-text' + (kind ? ` ${kind}` : '');
}

function clearRetryTimer(): void {
  if (retryTimer !== undefined) {
    window.clearTimeout(retryTimer);
    retryTimer = undefined;
  }
}

function syncControlDisabledState(): void {
  const disabled = isLoading;
  searchEl.disabled = disabled;
  clearSearchBtn.disabled = disabled;
  promptIdEl.disabled = disabled;
  clearPromptIdBtn.disabled = disabled;
  sortByEl.disabled = disabled;
  sortOrderBtn.disabled = disabled;
  dateFromEl.disabled = disabled;
  dateToEl.disabled = disabled;
  clearDatesBtn.disabled = disabled;
  for (const btn of datePresetBtns) {
    btn.disabled = disabled;
  }
  retryLoadBtn.disabled = disabled;
  downloadCsvBtn.disabled = disabled || isDownloadingCsv;

  for (const btn of filtersEl.querySelectorAll<HTMLButtonElement>('button')) {
    btn.disabled = disabled;
  }
  for (const btn of paginationEl.querySelectorAll<HTMLButtonElement>('.page-btn')) {
    btn.disabled = disabled || btn.dataset.boundaryDisabled === 'true';
  }
  for (const select of paginationEl.querySelectorAll<HTMLSelectElement>('select')) {
    select.disabled = disabled;
  }
  for (const input of paginationEl.querySelectorAll<HTMLInputElement>('input')) {
    input.disabled = disabled;
  }
}

function setLoadState(state: 'idle' | 'loading' | 'error'): void {
  isLoading = state === 'loading';
  loadStatusEl.className = 'load-status' + (state === 'error' ? ' error' : '');
  loadStatusEl.setAttribute('aria-busy', String(isLoading));
  listEl.setAttribute('aria-busy', String(isLoading));

  if (state === 'loading') {
    loadMessageEl.textContent = 'Loading\u2026';
    loadSpinnerEl.hidden = false;
    retryLoadBtn.hidden = true;
  } else if (state === 'error') {
    loadMessageEl.textContent = 'Reconnecting to log API\u2026';
    loadSpinnerEl.hidden = true;
    retryLoadBtn.hidden = false;
  } else {
    loadMessageEl.textContent = '';
    loadSpinnerEl.hidden = true;
    retryLoadBtn.hidden = true;
  }

  syncControlDisabledState();
}

function scheduleRetry(): void {
  if (retryTimer !== undefined) return;
  retryTimer = window.setTimeout(() => {
    retryTimer = undefined;
    void loadEntries();
  }, retryDelayMs);
}

retryLoadBtn.addEventListener('click', () => {
  clearRetryTimer();
  void loadEntries();
});

function goToPage(target: number, totalPages: number): void {
  const clamped = Math.min(Math.max(1, target), totalPages);
  if (clamped === (pagination.page || 1)) return;
  currentPage = clamped;
  updateUrl('push');
  void loadEntries();
}

function visiblePageItems(current: number, totalPages: number): Array<number | 'ellipsis'> {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, i) => i + 1);
  }
  const pages = new Set<number>([1, totalPages, current - 1, current, current + 1]);
  if (current <= 3) {
    pages.add(2);
    pages.add(3);
    pages.add(4);
  }
  if (current >= totalPages - 3) {
    pages.add(totalPages - 3);
    pages.add(totalPages - 2);
    pages.add(totalPages - 1);
  }
  const sorted = [...pages]
    .filter((page) => page >= 1 && page <= totalPages)
    .sort((a, b) => a - b);
  const items: Array<number | 'ellipsis'> = [];
  let previous: number | undefined;
  for (const page of sorted) {
    if (previous !== undefined && page - previous > 1) {
      items.push('ellipsis');
    }
    items.push(page);
    previous = page;
  }
  return items;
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
  prevBtn.disabled = isLoading || current <= 1;
  prevBtn.dataset.boundaryDisabled = String(current <= 1);
  prevBtn.addEventListener('click', () => {
    if (current > 1) {
      goToPage(current - 1, totalPages);
    }
  });
  paginationEl.appendChild(prevBtn);

  const pageNumbers = document.createElement('div');
  pageNumbers.className = 'page-numbers';
  for (const item of visiblePageItems(current, totalPages)) {
    if (item === 'ellipsis') {
      const ellipsis = document.createElement('span');
      ellipsis.className = 'page-ellipsis';
      ellipsis.setAttribute('aria-hidden', 'true');
      ellipsis.textContent = '\u2026';
      pageNumbers.appendChild(ellipsis);
      continue;
    }
    const pageBtn = document.createElement('button');
    pageBtn.type = 'button';
    pageBtn.className = 'page-btn page-number';
    pageBtn.textContent = String(item);
    if (item === current) {
      pageBtn.classList.add('current');
      pageBtn.setAttribute('aria-current', 'page');
      pageBtn.disabled = true;
      pageBtn.dataset.boundaryDisabled = 'true';
    } else {
      pageBtn.setAttribute('aria-label', `Go to page ${item}`);
      pageBtn.disabled = isLoading;
      pageBtn.addEventListener('click', () => goToPage(item, totalPages));
    }
    pageNumbers.appendChild(pageBtn);
  }
  paginationEl.appendChild(pageNumbers);

  const nextBtn = document.createElement('button');
  nextBtn.type = 'button';
  nextBtn.className = 'page-btn';
  nextBtn.textContent = 'Next \u2192';
  nextBtn.disabled = isLoading || current >= totalPages;
  nextBtn.dataset.boundaryDisabled = String(current >= totalPages);
  nextBtn.addEventListener('click', () => {
    if (current < totalPages) {
      goToPage(current + 1, totalPages);
    }
  });
  paginationEl.appendChild(nextBtn);

  const info = document.createElement('span');
  info.className = 'page-info';
  info.textContent = `Page ${current} of ${totalPages}`;
  paginationEl.appendChild(info);

  const jumpForm = document.createElement('form');
  jumpForm.className = 'page-jump';
  const jumpLabel = document.createElement('label');
  jumpLabel.className = 'page-jump-label';
  jumpLabel.textContent = 'Go to page ';
  const jumpInput = document.createElement('input');
  jumpInput.type = 'number';
  jumpInput.className = 'page-jump-input';
  jumpInput.min = '1';
  jumpInput.max = String(totalPages);
  jumpInput.step = '1';
  jumpInput.value = String(current);
  jumpInput.setAttribute('aria-label', `Go to page between 1 and ${totalPages}`);
  jumpInput.disabled = isLoading;
  jumpLabel.appendChild(jumpInput);
  const jumpBtn = document.createElement('button');
  jumpBtn.type = 'submit';
  jumpBtn.className = 'page-btn page-jump-btn';
  jumpBtn.textContent = 'Go';
  jumpBtn.disabled = isLoading;
  jumpForm.appendChild(jumpLabel);
  jumpForm.appendChild(jumpBtn);
  jumpForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const raw = jumpInput.value.trim();
    if (!/^\d+$/.test(raw)) {
      jumpInput.value = String(current);
      return;
    }
    const target = parseInt(raw, 10);
    if (target < 1 || target > totalPages) {
      jumpInput.value = String(current);
      return;
    }
    if (target !== current) {
      goToPage(target, totalPages);
    } else {
      jumpInput.value = String(current);
    }
  });
  paginationEl.appendChild(jumpForm);

  const sizeLabel = document.createElement('label');
  sizeLabel.className = 'page-size';
  sizeLabel.textContent = 'Per page ';
  const sizeSelect = document.createElement('select');
  for (const size of pageSizeOptions) {
    const opt = document.createElement('option');
    opt.value = String(size);
    opt.textContent = String(size);
    opt.selected = size === (pg.page_size || pageSize);
    sizeSelect.appendChild(opt);
  }
  sizeSelect.disabled = isLoading;
  sizeSelect.addEventListener('change', () => {
    pageSize = parseInt(sizeSelect.value, 10) || 10;
    currentPage = 1;
    updateUrl('push');
    void loadEntries();
  });
  sizeLabel.appendChild(sizeSelect);
  paginationEl.appendChild(sizeLabel);
}

function parseTimestamp(raw: string | undefined): Date | null {
  const value = (raw || '').trim();
  if (!value) return null;
  // Support both canonical ISO-8601 timestamps and legacy "YYYY-MM-DD HH:MM"
  // strings. Timestamps without an explicit offset are interpreted as local
  // time, matching the log API's legacy semantics.
  const normalized = value.replace(/^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})/, '$1T$2');
  const parsed = new Date(normalized);
  if (Number.isNaN(parsed.getTime())) return null;
  return parsed;
}

function localDayKey(date: Date): string {
  return (
    `${date.getFullYear()}-` +
    `${String(date.getMonth() + 1).padStart(2, '0')}-` +
    String(date.getDate()).padStart(2, '0')
  );
}

function calendarDayDiff(earlier: Date, later: Date): number {
  const earlierStart = new Date(earlier.getFullYear(), earlier.getMonth(), earlier.getDate()).getTime();
  const laterStart = new Date(later.getFullYear(), later.getMonth(), later.getDate()).getTime();
  return Math.round((laterStart - earlierStart) / 86400000);
}

function formatRelativeTimestamp(raw: string | undefined, nowMs: number): string {
  const date = parseTimestamp(raw);
  if (!date) return raw || '';
  const now = new Date(nowMs);
  const diffMs = nowMs - date.getTime();
  if (diffMs < 60000) return 'just now';
  const minutes = Math.floor(diffMs / 60000);
  if (minutes < 60) return `${minutes} min ago`;
  const dayDiff = calendarDayDiff(date, now);
  if (dayDiff <= 0) {
    const hours = Math.floor(minutes / 60);
    return `${hours} hr ago`;
  }
  if (dayDiff === 1) return 'yesterday';
  if (dayDiff < 7) return `${dayDiff} days ago`;
  return date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function formatDayHeader(dayKey: string, now: Date): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(dayKey)) return 'Unknown date';
  const [year, month, day] = dayKey.split('-').map((part) => parseInt(part, 10));
  const date = new Date(year, month - 1, day);
  if (Number.isNaN(date.getTime())) return 'Unknown date';
  const nowKey = localDayKey(now);
  if (dayKey === nowKey) return 'Today';
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (dayKey === localDayKey(yesterday)) return 'Yesterday';
  return date.toLocaleDateString(undefined, {
    weekday: 'long',
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  });
}

function updateRelativeTimestamps(): void {
  const nowMs = Date.now();
  const now = new Date(nowMs);
  for (const dateEl of listEl.querySelectorAll<HTMLElement>('.log-date[data-timestamp]')) {
    dateEl.textContent = formatRelativeTimestamp(dateEl.dataset.timestamp || '', nowMs);
  }
  for (const header of listEl.querySelectorAll<HTMLElement>('.log-day-header[data-day]')) {
    header.textContent = formatDayHeader(header.dataset.day || '', now);
  }
}

function createEntryCard(entry: LogEntry, nowMs: number): HTMLElement {
  const article = document.createElement('article');
  article.className = 'log-card';

  const meta = document.createElement('div');
  meta.className = 'log-meta';

  const metaLeft = document.createElement('div');
  metaLeft.className = 'log-meta-left';

  const dateSpan = document.createElement('span');
  dateSpan.className = 'log-date';
  dateSpan.dataset.timestamp = entry.timestamp || '';
  dateSpan.textContent = formatRelativeTimestamp(entry.timestamp, nowMs);
  if (entry.timestamp) {
    dateSpan.title = entry.timestamp;
  }
  metaLeft.appendChild(dateSpan);

  if (entry.author) {
    const authorSpan = document.createElement('span');
    authorSpan.className = 'log-author';
    authorSpan.textContent = `by ${entry.author}`;
    metaLeft.appendChild(authorSpan);
  }

  if (entry.prompt_id) {
    const pid = entry.prompt_id;
    const promptChip = document.createElement('button');
    promptChip.type = 'button';
    promptChip.className = 'prompt-id-chip';
    promptChip.textContent = pid;
    promptChip.title = `Filter logs by prompt ID ${pid}`;
    promptChip.setAttribute('aria-label', `Filter logs by prompt ID ${pid}`);
    promptChip.disabled = isLoading;
    promptChip.addEventListener('click', () => {
      if (isLoading) return;
      clearPromptTimer();
      promptId = pid;
      promptIdEl.value = pid;
      currentPage = 1;
      updateUrl('push');
      void loadEntries();
    });
    metaLeft.appendChild(promptChip);
  }

  const metaRight = document.createElement('div');
  metaRight.className = 'log-meta-right';

  const badgeSpan = document.createElement('span');
  const badgeText = entry.badge || 'Note';
  badgeSpan.className = 'badge';
  badgeSpan.dataset.tone = categoryTone(badgeText);
  badgeSpan.textContent = badgeText;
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
    const titleLabel = entry.title ? `"${entry.title}"` : 'this entry';
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'delete-btn';
    delBtn.title = `Delete ${titleLabel}`;
    delBtn.setAttribute('aria-label', `Delete ${titleLabel}`);
    delBtn.textContent = '\u00d7';

    const confirmWrap = document.createElement('span');
    confirmWrap.className = 'delete-confirm';
    confirmWrap.hidden = true;

    const confirmMsg = document.createElement('span');
    confirmMsg.className = 'delete-confirm-msg';
    confirmMsg.textContent = `Delete ${titleLabel}?`;
    confirmWrap.appendChild(confirmMsg);

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'delete-confirm-btn';
    confirmBtn.textContent = 'Delete';
    confirmWrap.appendChild(confirmBtn);

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'delete-cancel-btn';
    cancelBtn.textContent = 'Cancel';
    confirmWrap.appendChild(cancelBtn);

    delBtn.addEventListener('click', () => {
      confirmWrap.hidden = false;
      delBtn.hidden = true;
      cancelBtn.focus();
    });
    cancelBtn.addEventListener('click', () => {
      confirmWrap.hidden = true;
      delBtn.hidden = false;
      delBtn.focus();
    });
    confirmBtn.addEventListener('click', () => {
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      void deleteEntry(id).then((deleted) => {
        if (!deleted) {
          confirmBtn.disabled = false;
          cancelBtn.disabled = false;
        }
      });
    });

    metaRight.appendChild(delBtn);
    metaRight.appendChild(confirmWrap);
  }

  meta.appendChild(metaLeft);
  meta.appendChild(metaRight);

  const h2 = document.createElement('h2');
  h2.textContent = entry.title || '';

  const bodyContainer = document.createElement('div');
  bodyContainer.className = 'log-body-container clamped';

  const bodyDiv = document.createElement('div');
  bodyDiv.className = 'log-body';
  if (typeof entry.message_html === 'string') {
    bodyDiv.innerHTML = entry.message_html;
  } else {
    const fallbackP = document.createElement('p');
    fallbackP.textContent = entry.message || '';
    bodyDiv.appendChild(fallbackP);
  }
  bodyContainer.appendChild(bodyDiv);

  const fadeDiv = document.createElement('div');
  fadeDiv.className = 'log-body-fade';
  fadeDiv.setAttribute('aria-hidden', 'true');
  bodyContainer.appendChild(fadeDiv);

  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'log-body-toggle';
  toggleBtn.hidden = true;
  toggleBtn.setAttribute('aria-expanded', 'false');
  toggleBtn.textContent = 'Show more';
  toggleBtn.addEventListener('click', () => {
    const expanded = toggleBtn.getAttribute('aria-expanded') === 'true';
    toggleBtn.setAttribute('aria-expanded', String(!expanded));
    syncBodyOverflow(bodyContainer, bodyDiv, toggleBtn);
  });

  article.appendChild(meta);
  article.appendChild(h2);
  article.appendChild(bodyContainer);
  article.appendChild(toggleBtn);
  return article;
}

function syncBodyOverflow(
  container: HTMLElement,
  body: HTMLElement,
  toggleBtn: HTMLButtonElement,
): void {
  const expanded = toggleBtn.getAttribute('aria-expanded') === 'true';
  const wasClamped = container.classList.contains('clamped');
  container.classList.add('clamped');
  const overflows = body.scrollHeight > container.clientHeight + 1;
  if (!wasClamped && !overflows) {
    container.classList.remove('clamped');
  }
  if (!overflows) {
    container.classList.remove('clamped');
    toggleBtn.hidden = true;
    toggleBtn.setAttribute('aria-expanded', 'false');
    toggleBtn.textContent = 'Show more';
    return;
  }
  toggleBtn.hidden = false;
  if (expanded) {
    container.classList.remove('clamped');
    toggleBtn.textContent = 'Show less';
  } else {
    container.classList.add('clamped');
    toggleBtn.textContent = 'Show more';
  }
}

function syncAllBodyOverflows(): void {
  for (const container of listEl.querySelectorAll<HTMLElement>('.log-body-container')) {
    const body = container.querySelector<HTMLElement>('.log-body');
    const toggleBtn = container.parentElement?.querySelector<HTMLButtonElement>('.log-body-toggle');
    if (body && toggleBtn) {
      syncBodyOverflow(container, body, toggleBtn);
    }
  }
}

function emptyStateMessage(hasFilters: boolean, totalAll: number): string {
  if (totalAll === 0) return 'No log entries yet.';
  return hasFilters
    ? 'No entries match the current filters.'
    : 'No log entries yet.';
}

function renderEntries(entries: LogEntry[], pg: Pagination | undefined): void {
  const totalCount = pg && typeof pg.total === 'number' ? pg.total : entries.length;
  const totalAll = pg && typeof pg.total_all === 'number' ? pg.total_all : entries.length;
  const page = pg && pg.page ? pg.page : 1;
  const size = pg && pg.page_size ? pg.page_size : pageSize;
  const hasFilters = Boolean(hasCategoryFilter() || dateFrom || dateTo || searchQuery || promptId);
  const emptyMessage = emptyStateMessage(hasFilters, totalAll);

  if (totalCount === 0 || entries.length === 0) {
    summaryEl.textContent = emptyMessage;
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
    empty.textContent = emptyMessage;
    listEl.appendChild(empty);
    renderPagination(pg);
    return;
  }

  const nowMs = Date.now();
  const now = new Date(nowMs);
  let currentGroupKey: string | null = null;
  let currentGroupEl: HTMLElement | null = null;
  for (const entry of entries) {
    if (sortField !== 'created') {
      listEl.appendChild(createEntryCard(entry, nowMs));
      continue;
    }
    const parsed = parseTimestamp(entry.timestamp);
    const dayKey = parsed ? localDayKey(parsed) : 'unknown';
    if (dayKey !== currentGroupKey || !currentGroupEl) {
      currentGroupKey = dayKey;
      currentGroupEl = document.createElement('section');
      currentGroupEl.className = 'log-day-group';
      const header = document.createElement('div');
      header.className = 'log-day-header';
      header.setAttribute('role', 'heading');
      header.setAttribute('aria-level', '2');
      header.dataset.day = dayKey;
      header.textContent = formatDayHeader(dayKey, now);
      currentGroupEl.appendChild(header);
      listEl.appendChild(currentGroupEl);
    }
    currentGroupEl.appendChild(createEntryCard(entry, nowMs));
  }
  syncAllBodyOverflows();
  renderPagination(pg);
}

type DatePreset = 'today' | 'last7' | 'last30' | 'this-month';

function presetDateRange(preset: DatePreset, now = new Date()): { from: string; to: string } {
  const today = localDayKey(now);
  if (preset === 'today') {
    return { from: today, to: today };
  }
  if (preset === 'this-month') {
    const first = new Date(now.getFullYear(), now.getMonth(), 1);
    return { from: localDayKey(first), to: today };
  }
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  start.setDate(start.getDate() - (preset === 'last7' ? 6 : 29));
  return { from: localDayKey(start), to: today };
}

function setDateFilterError(message: string): void {
  if (message) {
    dateErrorEl.textContent = message;
    dateErrorEl.hidden = false;
    dateFromEl.setAttribute('aria-invalid', 'true');
    dateToEl.setAttribute('aria-invalid', 'true');
  } else {
    dateErrorEl.textContent = '';
    dateErrorEl.hidden = true;
    dateFromEl.removeAttribute('aria-invalid');
    dateToEl.removeAttribute('aria-invalid');
  }
}

function updateDatePresetStates(): void {
  const now = new Date();
  for (const btn of datePresetBtns) {
    const preset = btn.dataset.datePreset as DatePreset | undefined;
    if (!preset) continue;
    const range = presetDateRange(preset, now);
    const active = dateFrom === range.from && dateTo === range.to;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  }
}

function clearDateTimer(): void {
  if (dateTimer !== undefined) {
    window.clearTimeout(dateTimer);
    dateTimer = undefined;
  }
}

function commitDateFilter(): void {
  const nextFrom = dateFromEl.value || '';
  const nextTo = dateToEl.value || '';
  if (nextFrom && nextTo && nextFrom > nextTo) {
    setDateFilterError('"From" date must be on or before the "To" date.');
    updateDatePresetStates();
    return;
  }
  setDateFilterError('');
  dateFrom = nextFrom;
  dateTo = nextTo;
  currentPage = 1;
  updateDatePresetStates();
  updateUrl('push');
  void loadEntries();
}

function scheduleDateFilter(): void {
  clearDateTimer();
  dateTimer = window.setTimeout(() => {
    dateTimer = undefined;
    commitDateFilter();
  }, 300);
}

function onDateFilterChange(): void {
  clearDateTimer();
  commitDateFilter();
}

dateFromEl.addEventListener('input', scheduleDateFilter);
dateToEl.addEventListener('input', scheduleDateFilter);
dateFromEl.addEventListener('change', onDateFilterChange);
dateToEl.addEventListener('change', onDateFilterChange);
for (const btn of datePresetBtns) {
  btn.addEventListener('click', () => {
    const preset = btn.dataset.datePreset as DatePreset | undefined;
    if (!preset) return;
    const range = presetDateRange(preset);
    dateFromEl.value = range.from;
    dateToEl.value = range.to;
    clearDateTimer();
    commitDateFilter();
  });
}
clearDatesBtn.addEventListener('click', () => {
  dateFromEl.value = '';
  dateToEl.value = '';
  clearDateTimer();
  commitDateFilter();
});

function scheduleSearch(): void {
  searchQuery = searchEl.value.trim();
  if (searchTimer !== undefined) {
    window.clearTimeout(searchTimer);
  }
  searchTimer = window.setTimeout(() => {
    searchTimer = undefined;
    currentPage = 1;
    updateUrl('push');
    void loadEntries();
  }, 300);
}

searchEl.addEventListener('input', scheduleSearch);
searchEl.addEventListener('search', scheduleSearch);
clearSearchBtn.addEventListener('click', () => {
  if (searchTimer !== undefined) {
    window.clearTimeout(searchTimer);
    searchTimer = undefined;
  }
  searchEl.value = '';
  searchQuery = '';
  currentPage = 1;
  updateUrl('push');
  void loadEntries();
  searchEl.focus();
});

function clearPromptTimer(): void {
  if (promptTimer !== undefined) {
    window.clearTimeout(promptTimer);
    promptTimer = undefined;
  }
}

function commitPromptFilter(): void {
  clearPromptTimer();
  promptId = parsePromptId(promptIdEl.value);
  promptIdEl.value = promptId;
  currentPage = 1;
  updateUrl('push');
  void loadEntries();
}

function schedulePromptFilter(): void {
  promptId = parsePromptId(promptIdEl.value);
  clearPromptTimer();
  promptTimer = window.setTimeout(() => {
    promptTimer = undefined;
    currentPage = 1;
    updateUrl('push');
    void loadEntries();
  }, 300);
}

promptIdEl.addEventListener('input', schedulePromptFilter);
promptIdEl.addEventListener('search', schedulePromptFilter);
promptIdEl.addEventListener('change', commitPromptFilter);
clearPromptIdBtn.addEventListener('click', () => {
  clearPromptTimer();
  promptIdEl.value = '';
  promptId = '';
  currentPage = 1;
  updateUrl('push');
  void loadEntries();
  promptIdEl.focus();
});

sortByEl.addEventListener('change', () => {
  sortField = parseSortField(sortByEl.value);
  currentPage = 1;
  updateSortControls();
  updateUrl('push');
  void loadEntries();
});
sortOrderBtn.addEventListener('click', () => {
  if (isLoading) return;
  sortOrder = sortOrder === 'desc' ? 'asc' : 'desc';
  currentPage = 1;
  updateSortControls();
  updateUrl('push');
  void loadEntries();
});

function appendFilterParams(params: URLSearchParams): void {
  for (const cat of includedCategories) params.append('include', cat);
  for (const cat of excludedCategories) params.append('exclude', cat);
  if (dateFrom) params.set('from', dateFrom);
  if (dateTo) params.set('to', dateTo);
  if (searchQuery) params.set('q', searchQuery);
  if (promptId) params.set('prompt_id', promptId);
  if (sortField !== defaultSortField) params.set('sort', sortField);
  if (sortOrder !== defaultSortOrder) params.set('order', sortOrder);
}

function buildLogQuery(): string {
  const params = new URLSearchParams();
  params.set('page', String(currentPage));
  params.set('page_size', String(pageSize));
  appendFilterParams(params);
  return params.toString();
}

function csvEscape(value: string): string {
  return /[",\r\n]/.test(value) ? `"${value.replace(/"/g, '""')}"` : value;
}

function buildCsv(entries: LogEntry[]): string {
  const header = ['Timestamp', 'Category', 'Author', 'Title', 'Message'];
  const rows = entries.map((entry) =>
    [
      entry.timestamp || '',
      entry.badge || '',
      entry.author || '',
      entry.title || '',
      entry.message || '',
    ].map(csvEscape).join(','),
  );
  return [header.join(','), ...rows].join('\r\n') + '\r\n';
}

async function downloadResultsCsv(): Promise<void> {
  if (isDownloadingCsv || isLoading) return;
  isDownloadingCsv = true;
  syncControlDisabledState();
  downloadCsvBtn.textContent = 'Downloading...';
  try {
    const allEntriesForExport: LogEntry[] = [];
    const exportPageSize = 100;
    let page = 1;
    let totalPages = 1;

    do {
      const params = new URLSearchParams();
      params.set('page', String(page));
      params.set('page_size', String(exportPageSize));
      appendFilterParams(params);
      const res = await fetch(`${apiBase}/api/logs?${params.toString()}`, { cache: 'no-store' });
      if (!res.ok) {
        setStatus('Failed to download results.', 'err');
        return;
      }
      const data = (await res.json()) as LogsPayload;
      const entries = Array.isArray(data.entries) ? data.entries : [];
      allEntriesForExport.push(...entries);
      totalPages = data.pagination?.total_pages || 1;
      if (entries.length === 0) break;
      page += 1;
    } while (page <= totalPages);

    const csv = buildCsv(allEntriesForExport);
    const blob = new Blob(['\uFEFF', csv], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    const now = new Date();
    const dateStamp = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
    link.href = url;
    link.download = `log-results-${dateStamp}.csv`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    setStatus(`Downloaded ${allEntriesForExport.length} ${allEntriesForExport.length === 1 ? 'entry' : 'entries'}.`, 'ok');
  } catch {
    setStatus('Could not reach log API on port 8085.', 'err');
  } finally {
    isDownloadingCsv = false;
    syncControlDisabledState();
    downloadCsvBtn.textContent = 'Download Results';
  }
}

downloadCsvBtn.addEventListener('click', () => void downloadResultsCsv());

async function loadEntries(): Promise<void> {
  const seq = ++loadSeq;
  clearRetryTimer();
  setLoadState('loading');
  try {
    const res = await fetch(`${apiBase}/api/logs?${buildLogQuery()}`, { cache: 'no-store' });
    if (seq !== loadSeq) return;
    if (!res.ok) {
      throw new Error(`Log API returned HTTP ${res.status}`);
    }
    const data = (await res.json()) as LogsPayload;
    if (seq !== loadSeq) return;
    syncState(data);
    updateUrl('replace');
    setLoadState('idle');
  } catch {
    if (seq !== loadSeq) return;
    setLoadState('error');
    scheduleRetry();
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

async function deleteEntry(id: string): Promise<boolean> {
  try {
    const res = await fetch(`${apiBase}/api/logs/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
    const data = (await res.json()) as ApiError;
    if (!res.ok) {
      setStatus(data.error || 'Failed to delete entry.', 'err');
      return false;
    }
    await loadEntries();
    setStatus('Entry deleted.', 'ok');
    return true;
  } catch {
    setStatus('Could not reach log API on port 8085.', 'err');
    return false;
  }
}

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

let resizeRaf: number | undefined;
window.addEventListener('resize', () => {
  if (resizeRaf !== undefined) return;
  resizeRaf = window.requestAnimationFrame(() => {
    resizeRaf = undefined;
    syncAllBodyOverflows();
  });
});
listEl.addEventListener('load', () => syncAllBodyOverflows(), true);

void loadEntries();
window.setInterval(() => void checkForUpdates(), 3000);
window.setInterval(updateRelativeTimestamps, 60000);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    updateRelativeTimestamps();
    void checkForUpdates();
  }
});
window.addEventListener('focus', () => void checkForUpdates());
window.addEventListener('popstate', () => {
  if (searchTimer !== undefined) {
    window.clearTimeout(searchTimer);
    searchTimer = undefined;
  }
  clearPromptTimer();
  clearDateTimer();
  applyQueryState(readQueryStateFromUrl());
  void loadEntries();
});
