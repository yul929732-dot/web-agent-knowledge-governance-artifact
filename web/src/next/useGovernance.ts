import { useEffect, useState } from "react";
import {
  governance,
  type ActiveSelection,
  type Candidate,
  type Decision,
  type Version,
} from "./api";

import {
  demoActive,
  demoActiveV2,
  demoCandidates,
  demoDecisions,
  demoDecisionsV2,
  demoVersions,
} from "./demo";

/** 治理记录读取失败的占位 key，由界面层翻译。 */
export const GOVERNANCE_ERROR_KEY = "governance.readFailed";

export type GovernanceState = {
  okuId: string | null;
  okuIds: string[];
  versions: Version[];
  active: ActiveSelection | null;
  decisions: Decision[];
  candidates: Candidate[];
  loading: boolean;
  error: string | null;
};

const EMPTY: GovernanceState = {
  okuId: null,
  okuIds: [],
  versions: [],
  active: null,
  decisions: [],
  candidates: [],
  loading: false,
  error: null,
};

/**
 * 治理数据。
 * OKU 定位顺序：当前运行冻结快照的 oku_id → 候选草稿里的 source.oku_id。
 * 两者都没有就说明这个后端还没有可定位的治理对象，保持空态而不是套示例。
 */
export function useGovernance(
  mode: "loading" | "live" | "demo",
  preferredOku: string | null,
  tick: number,
): GovernanceState {
  const [state, setState] = useState<GovernanceState>(EMPTY);

  useEffect(() => {
    let alive = true;
    if (mode === "loading") {
      setState(EMPTY);
      return;
    }
    if (mode === "demo") {
      const asOfV2 =
        new URLSearchParams(window.location.search).get("asof") === "v2";
      const active = asOfV2 ? demoActiveV2 : demoActive;
      setState({
        okuId: active.pointer.oku_id,
        okuIds: [active.pointer.oku_id],
        versions: demoVersions,
        active,
        decisions: asOfV2 ? demoDecisionsV2 : demoDecisions,
        candidates: demoCandidates,
        loading: false,
        error: null,
      });
      return;
    }
    setState((s) => ({ ...s, loading: true, error: null }));
    (async () => {
      try {
        const candidates = await governance.candidates();
        const ids = [
          ...new Set(
            candidates
              .map((c) => c.proposal?.draft?.source?.oku_id)
              .filter((id): id is string => Boolean(id)),
          ),
        ];
        const okuId = preferredOku ?? ids[0] ?? null;
        if (!okuId) {
          if (alive) setState({ ...EMPTY, candidates, okuIds: ids });
          return;
        }
        const [versions, decisions, active] = await Promise.all([
          governance.versions(okuId),
          governance.decisions(okuId),
          // 未初始化时 /active 是 404，这不是错误，是「还没有生效指针」。
          governance.active(okuId).catch(() => null),
        ]);
        if (!alive) return;
        setState({
          okuId,
          okuIds: preferredOku ? [...new Set([preferredOku, ...ids])] : ids,
          versions,
          active,
          decisions: [...decisions].sort((a, b) =>
            b.created_at.localeCompare(a.created_at),
          ),
          candidates,
          loading: false,
          error: null,
        });
      } catch (e) {
        if (!alive) return;
        setState((s) => ({
          ...s,
          loading: false,
          error: e instanceof Error ? e.message : GOVERNANCE_ERROR_KEY,
        }));
      }
    })();
    return () => {
      alive = false;
    };
  }, [mode, preferredOku, tick]);

  return state;
}
