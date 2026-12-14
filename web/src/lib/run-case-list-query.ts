export const pageSizes = [10, 20, 50, 100] as const;
const defaultPageSize = pageSizes[0];

export const resultLabels = new Map([
  ["all", "全部"],
  ["passed", "通过"],
  ["failed", "失败"],
  ["error", "错误"],
  ["skipped", "跳过"],
  ["cancelled", "已停止"],
  ["running", "执行中"],
  ["pending", "待执行"],
]);

export const categoryLabels = new Map([
  ["all", "全部路径"],
  ["fast", "快路径"],
  ["medium", "中路径"],
  ["slow", "慢路径"],
]);

export type CaseListQuery = Partial<Record<"result" | "category" | "asr" | "page" | "pageSize" | "q", string | string[]>>;

type CaseListState = { result: string; category: string; asrMismatch?: boolean; pageSize: number; page?: number; q?: string };

export function parseCaseListQuery(query: CaseListQuery) {
  const result = typeof query.result === "string" && resultLabels.has(query.result) ? query.result : "all";
  const category = typeof query.category === "string" && categoryLabels.has(query.category) ? query.category : "all";
  const pageSize = pageSizes.find((size) => String(size) === query.pageSize) ?? defaultPageSize;
  const pageNumber = typeof query.page === "string" && /^\d+$/.test(query.page) ? Number(query.page) : 1;
  const q = typeof query.q === "string" ? query.q.trim() : "";
  return { result, category, asrMismatch: query.asr === "mismatch", pageSize, q,
    page: Number.isSafeInteger(pageNumber) ? Math.max(1, pageNumber) : 1 };
}

export function caseListSearch({ result, category, asrMismatch, pageSize, page = 1, q }: CaseListState) {
  const query = new URLSearchParams();
  if (result !== "all") query.set("result", result);
  if (category !== "all") query.set("category", category);
  if (asrMismatch) query.set("asr", "mismatch");
  if (q) query.set("q", q);
  if (pageSize !== defaultPageSize) query.set("pageSize", String(pageSize));
  if (page > 1) query.set("page", String(page));
  const search = query.toString();
  return search ? `?${search}` : "";
}

export function caseListHref(jobId: string, state: CaseListState) {
  return `/runs/${encodeURIComponent(jobId)}${caseListSearch(state)}`;
}
