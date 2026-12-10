import type { components } from "../api/generated";
import { request, terminal } from "../api/client";
import type { Lang } from "../i18n";

export type DTO<K extends keyof components["schemas"]> =
  components["schemas"][K];

export type PublicEvent = DTO<"PublicEvent">;
export type EventPage = DTO<"EventPage">;
export type Job = DTO<"JobView">;
export type Episode = DTO<"EpisodeView">;
export type Pair = DTO<"PairView">;
export type Candidate = DTO<"CandidateView">;
export type Version = DTO<"VersionView">;
export type Decision = DTO<"DecisionView">;
export type ActiveSelection = DTO<"ActiveSelection">;
export type Evaluation = DTO<"Evaluation">;
export type KnowledgeVersion = DTO<"KnowledgeVersion">;
export type StepView = DTO<"StepView">;
/** 两类运行配置都带 task_name；这里只消费这一项，用结构类型而非 DTO 名。 */
export type RunConfig = { task_name: string };

export { terminal };

export type Condition = "K-on" | "K-off" | "single";

/**
 * 运行列表条目。
 * 只放 JobView 真实存在的字段；condition / pair_id / reward 全部由 /pairs 推导，
 * 推导不出来就是 null，不给默认任务名、不猜 reward。
 */
export type RunSummary = {
  run_id: string;
  status: Job["status"];
  phase: Job["phase"];
  source: Job["source"];
  created_at: string;
  condition: Condition;
  pair_id: string | null;
  reward: number | null;
};

export type RunDetail = {
  job: Job | null;
  episode: Episode | null;
  events: PublicEvent[];
  /** 最后一页 partial：尾行未写完，或 episode 仍处于 pending。 */
  partial: boolean;
  /** 是否已读到流末尾（false 时统计只能标注为「已读部分」）。 */
  complete: boolean;
  cursor: string | null;
  /** steps.jsonl 的 StepView 列表；imported run 走 view-cache，读不到就是 []。 */
  steps: StepView[];
  stepsCursor: string | null;
  stepsPartial: boolean;
  /** 游标被后端判为 reset_required 的次数。 */
  resets: number;
  pages: number;
  /** 来自 resolved_config.json 的 task_name；读不到就是 null，不给默认任务名。 */
  taskName: string | null;
  /** 来自 knowledge-snapshot.json 的冻结版本；没有快照就是 null。 */
  snapshot: KnowledgeVersion | null;
};

export const emptyDetail: RunDetail = {
  job: null,
  episode: null,
  events: [],
  partial: false,
  complete: false,
  cursor: null,
  steps: [],
  stepsCursor: null,
  stepsPartial: false,
  resets: 0,
  pages: 0,
  taskName: null,
  snapshot: null,
};

const enc = encodeURIComponent;

export async function fetchHealth(signal?: AbortSignal) {
  return request<{ status: string }>("/health", signal);
}

/** /jobs 的 next_cursor 是 run_id，按 run_id 升序；这里按 created_at 倒序重排展示。 */
export async function fetchRuns(signal?: AbortSignal): Promise<Job[]> {
  const items: Job[] = [];
  let cursor: string | undefined;
  for (let i = 0; i < 20; i += 1) {
    const qs = cursor ? `?limit=50&cursor=${enc(cursor)}` : "?limit=50";
    const page = await request<{ items: Job[]; next_cursor?: string | null }>(
      `/jobs${qs}`,
      signal,
    );
    items.push(...page.items);
    if (!page.next_cursor) break;
    cursor = page.next_cursor;
  }
  return items.sort((a, b) => b.created_at.localeCompare(a.created_at));
}

export async function fetchJob(runId: string, signal?: AbortSignal) {
  return request<Job>(`/jobs/${enc(runId)}`, signal);
}

/** episode 在 pending 时返回 202；client 把非 2xx 之外的 202 当成功，这里兜底 null。 */
export async function fetchEpisode(runId: string, signal?: AbortSignal) {
  return request<Episode>(`/runs/${enc(runId)}/episode`, signal).catch(
    () => null,
  );
}

/**
 * 事件页大小由后端硬编码（50 行且 256KiB 上限），limit 查询参数会被忽略，所以不传。
 */
export async function fetchEventPage(
  runId: string,
  cursor?: string | null,
  signal?: AbortSignal,
): Promise<EventPage> {
  const qs = cursor ? `?cursor=${enc(cursor)}` : "";
  return request<EventPage>(`/runs/${enc(runId)}/events${qs}`, signal);
}

/** steps 与 events 同一条 lines() 语义：50 行/256KiB 硬编码，partial 不签发游标。 */
export async function fetchStepPage(
  runId: string,
  cursor?: string | null,
  signal?: AbortSignal,
): Promise<DTO<"StepPage">> {
  const qs = cursor ? `?cursor=${enc(cursor)}` : "";
  return request<DTO<"StepPage">>(`/runs/${enc(runId)}/steps${qs}`, signal);
}

export async function fetchPairs(signal?: AbortSignal): Promise<Pair[]> {
  const items: Pair[] = [];
  let cursor: string | undefined;
  for (let i = 0; i < 20; i += 1) {
    const qs = cursor ? `?limit=50&cursor=${enc(cursor)}` : "?limit=50";
    const page = await request<{ items: Pair[]; next_cursor?: string | null }>(
      `/pairs${qs}`,
      signal,
    );
    items.push(...page.items);
    if (!page.next_cursor) break;
    cursor = page.next_cursor;
  }
  return items;
}

export type RunIndex = Map<
  string,
  { condition: Condition; pair_id: string; reward: number | null }
>;

/** 只有配对能证明某次运行是 K-on 还是 K-off；没有配对就是 single。 */
export function indexPairs(pairs: Pair[]): RunIndex {
  const map: RunIndex = new Map();
  for (const pair of pairs) {
    const sides: Array<[Condition, DTO<"PairSide"> | null | undefined]> = [
      ["K-off", pair.result.control],
      ["K-on", pair.result.treatment],
    ];
    for (const [condition, side] of sides) {
      if (!side) continue;
      map.set(side.run_id, {
        condition,
        pair_id: pair.pair_id,
        reward: side.evaluation?.reward ?? null,
      });
    }
  }
  return map;
}

export function toSummary(job: Job, index: RunIndex): RunSummary {
  const hit = index.get(job.run_id);
  return {
    run_id: job.run_id,
    status: job.status,
    phase: job.phase,
    source: job.source,
    created_at: job.created_at,
    condition: hit?.condition ?? "single",
    pair_id: hit?.pair_id ?? null,
    reward: hit?.reward ?? null,
  };
}

/** 表头 reward：episode 自己的 evaluation 优先，其次配对侧的冻结值。 */
export function rewardOf(
  detail: RunDetail | null,
  run: RunSummary | null,
): number | null {
  const fromEpisode = detail?.episode?.episode?.evaluation?.reward;
  if (typeof fromEpisode === "number") return fromEpisode;
  return run?.reward ?? null;
}

/** 运行前是否把知识选进了选择集：只看 episode 的 KnowledgeSelection。 */
export function availabilityOf(detail: RunDetail | null): boolean | null {
  const selection = detail?.episode?.episode?.knowledge_selection;
  if (!selection) return null;
  return selection.available;
}

export const governance = {
  async candidates(signal?: AbortSignal): Promise<Candidate[]> {
    const items: Candidate[] = [];
    let cursor: string | undefined;
    for (let i = 0; i < 20; i += 1) {
      const qs = cursor ? `?limit=50&cursor=${enc(cursor)}` : "?limit=50";
      const page = await request<{
        items: Candidate[];
        next_cursor?: string | null;
      }>(`/candidates${qs}`, signal);
      items.push(...page.items);
      if (!page.next_cursor) break;
      cursor = page.next_cursor;
    }
    return items;
  },
  async versions(okuId: string, signal?: AbortSignal): Promise<Version[]> {
    const items: Version[] = [];
    let cursor: number | undefined;
    for (let i = 0; i < 20; i += 1) {
      const qs =
        cursor !== undefined ? `?limit=50&cursor=${cursor}` : "?limit=50";
      const page = await request<{
        items: Version[];
        next_cursor?: number | null;
      }>(`/knowledge/${enc(okuId)}/versions${qs}`, signal);
      items.push(...page.items);
      if (page.next_cursor == null) break;
      cursor = page.next_cursor;
    }
    return items;
  },
  async decisions(okuId: string, signal?: AbortSignal): Promise<Decision[]> {
    const items: Decision[] = [];
    let cursor: number | undefined;
    for (let i = 0; i < 20; i += 1) {
      const qs =
        cursor !== undefined ? `?limit=50&cursor=${cursor}` : "?limit=50";
      const page = await request<{
        items: Decision[];
        next_cursor?: number | null;
      }>(`/knowledge/${enc(okuId)}/decisions${qs}`, signal);
      items.push(...page.items);
      if (page.next_cursor == null) break;
      cursor = page.next_cursor;
    }
    return items;
  },
  active: (okuId: string, signal?: AbortSignal) =>
    request<ActiveSelection>(`/knowledge/${enc(okuId)}/active`, signal),
};

const idCache = new Map<string, Promise<string>>();

/** 公开 artifact 的 id = sha256(相对路径) 的前 24 位十六进制（app.py:640），前端可自算。 */
export function artifactId(path: string): Promise<string> {
  const cached = idCache.get(path);
  if (cached) return cached;
  const task = crypto.subtle
    .digest("SHA-256", new TextEncoder().encode(path))
    .then((buf) =>
      [...new Uint8Array(buf)]
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("")
        .slice(0, 24),
    );
  idCache.set(path, task);
  return task;
}

export type RunArtifacts = {
  config: RunConfig | null;
  snapshot: KnowledgeVersion | null;
};

/**
 * 只有完整性 valid 的已发布 episode 才开放 artifact 读取。
 * 白名单里的两份 JSON 正好补上 JobView 缺的任务名与冻结知识版本。
 */
export async function fetchRunArtifacts(
  runId: string,
  episode: Episode | null,
  signal?: AbortSignal,
): Promise<RunArtifacts> {
  const empty: RunArtifacts = { config: null, snapshot: null };
  const doc = episode?.episode;
  if (!doc || episode?.integrity.status !== "valid") return empty;
  const paths = new Set(doc.artifact_manifest.map((ref) => ref.path));
  const read = async <T>(path: string): Promise<T | null> => {
    if (!paths.has(path)) return null;
    try {
      const id = await artifactId(path);
      return await request<T>(`/runs/${enc(runId)}/artifacts/${id}`, signal);
    } catch {
      return null;
    }
  };
  const [config, snapshot] = await Promise.all([
    read<RunConfig>("resolved_config.json"),
    read<KnowledgeVersion>("knowledge-snapshot.json"),
  ]);
  return { config, snapshot };
}

export function shortId(id: string, head = 8) {
  return id.length > head ? id.slice(0, head) : id;
}

export function relative(iso: string, lang: Lang = "en") {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const diff = Date.now() - then;
  const min = Math.round(diff / 60000);
  const zh = lang === "zh";
  if (min < 1) return zh ? "刚刚" : "just now";
  if (min < 60) return zh ? `${min} 分钟前` : `${min} min ago`;
  const hour = Math.round(min / 60);
  if (hour < 24) return zh ? `${hour} 小时前` : `${hour} h ago`;
  const d = new Date(then);
  if (!zh) return d.toISOString().slice(0, 10);
  return d.toLocaleDateString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
  });
}

export function stamp(iso: string | null | undefined, lang: Lang = "en") {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  if (lang === "en") {
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  return d.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
