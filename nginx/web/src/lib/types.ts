export interface LogEntry {
  id?: string;
  timestamp?: string;
  badge?: string;
  author?: string;
  title?: string;
  message?: string;
  message_html?: string;
}

export interface Pagination {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
  total_all: number;
}

export interface LogsPayload {
  entries?: LogEntry[];
  categories?: string[];
  version?: string;
  pagination?: Partial<Pagination>;
}

export interface LogQueryState {
  includedCategories: string[];
  excludedCategories: string[];
  dateFrom: string;
  dateTo: string;
  searchQuery: string;
  currentPage: number;
  pageSize: number;
}

export interface ApiError {
  error?: string;
}
