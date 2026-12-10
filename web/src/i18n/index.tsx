import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { zh, type Key } from "./dict.zh";
import { en } from "./dict.en";

export type Lang = "en" | "zh";
export type { Key };

const DICTS: Record<Lang, Record<Key, string>> = { en, zh };

function isLang(value: string | null): value is Lang {
  return value === "en" || value === "zh";
}

/** 初始化顺序：?lang= > localStorage > en。URL 参数会被写回，保证截图与手动切换一致。 */
function initialLang(): Lang {
  try {
    const query = new URLSearchParams(window.location.search).get("lang");
    if (isLang(query)) return query;
    const saved = window.localStorage.getItem("wkg.lang");
    if (isLang(saved)) return saved;
  } catch {
    // localStorage 不可用时按默认英文处理
  }
  return "en";
}

type LangValue = { lang: Lang; setLang: (next: Lang) => void };

const LangContext = createContext<LangValue>({
  lang: "en",
  setLang: () => undefined,
});

export function LangProvider({ children }: { children: ReactNode }) {
  const [lang, setLang] = useState<Lang>(initialLang);

  useEffect(() => {
    try {
      const query = new URLSearchParams(window.location.search).get("lang");
      if (isLang(query)) window.localStorage.setItem("wkg.lang", query);
    } catch {
      // 忽略存储失败，语言仍按本次选择生效
    }
  }, []);

  useEffect(() => {
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    document.title = DICTS[lang]["app.title"];
    try {
      window.localStorage.setItem("wkg.lang", lang);
    } catch {
      // 忽略存储失败
    }
  }, [lang]);

  const value = useMemo<LangValue>(() => ({ lang, setLang }), [lang]);
  return <LangContext.Provider value={value}>{children}</LangContext.Provider>;
}

export function useLang() {
  return useContext(LangContext);
}

/** 取词函数。未登记的 key 直接回显 key，便于开发时发现遗漏。 */
export function useT() {
  const { lang } = useLang();
  return useCallback(
    (key: Key, vars?: Record<string, string | number>) => {
      let text = DICTS[lang][key] ?? key;
      if (vars) {
        for (const [name, value] of Object.entries(vars)) {
          text = text.split(`{${name}}`).join(String(value));
        }
      }
      return text;
    },
    [lang],
  );
}

export function pluralKey(n: number, one: Key, many: Key): Key {
  return n === 1 ? one : many;
}
