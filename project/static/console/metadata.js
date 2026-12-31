export const TITLES = {
  overview: "总览",
  game: "米游社",
  accounts: "米游社账号",
  sign: "米游社签到",
  redeem: "原神兑换码",
  ai: "AI 签到工具",
  stats: "统计与日志",
  plugins: "插件管理",
  settings: "设置",
  mail: "邮件设置",
  about: "关于",
};

export const SAFE_ICON_NAME = /^[a-z0-9-]{1,40}$/;
const NAV_RANK_MIN = -10000;
const NAV_RANK_MAX = 100000;
export const MODULE_RANK = Object.freeze({
  "miyoushe-account": 10,
  "automation-workspace": 20,
  "miyoushe-sign": 30,
  "genshin-redeem": 40,
  "starrail-codes": 50,
  "game-updates": 60,
  "genshin-events": 70,
  "genshin-notes": 80,
  "skland-account": 100,
  "skland-sign": 110,
  "ai-checkin": 120,
  "mail-delivery": 130,
});
const MODULE_RANK_FALLBACK = Number.MAX_SAFE_INTEGER;
export function normalizeNavRank(value) {
  return Number.isInteger(value) && value >= NAV_RANK_MIN && value <= NAV_RANK_MAX
    ? value
    : null;
}

export function moduleRank(item) {
  const id = typeof item === "string" ? item : item?.id;
  const declared = normalizeNavRank(item?.nav_rank);
  if (declared !== null) return declared;
  return id && Object.hasOwn(MODULE_RANK, id) ? MODULE_RANK[id] : MODULE_RANK_FALLBACK;
}
export function compareModules(a, b) {
  const idA = typeof a === "string" ? a : String(a?.id ?? "");
  const idB = typeof b === "string" ? b : String(b?.id ?? "");
  return moduleRank(a) - moduleRank(b) || idA.localeCompare(idB);
}

export const LEGACY_PLATFORMS = {
  "miyoushe-account": "miyoushe", "miyoushe-sign": "miyoushe",
  "genshin-redeem": "miyoushe",
  "genshin-events": "miyoushe", "starrail-codes": "miyoushe",
  "skland-account": "skland", "skland-sign": "skland",
};
export const PLATFORM_TITLES = { miyoushe: "米游社", skland: "森空岛" };
export const GAME_NOTICE_ROUTES = {
  "miyoushe/game-notices": "miyoushe",
  "skland/game-notices": "skland",
};
export const DEFAULT_GAME_NOTICE = "miyoushe/game-notices";

export function phase(item) {
  return item.stopping ? "停止中" : item.environment_ready === false ? "环境缺失" : item.active ? "运行中" : "已停止";
}
export function pluginStatus(item) {
  if (item.error || item.stopping || item.environment_ready === false) return "attention";
  return item.active ? "running" : "stopped";
}
export const LEGACY_PLUGIN_ICONS = Object.freeze({
  "automation-workspace": "layout-dashboard", "miyoushe-account": "users", "miyoushe-sign": "calendar-check",
  "genshin-redeem": "ticket", "mail-delivery": "mail", "ai-checkin": "sparkles",
  "genshin-events": "calendar-days", "skland-account": "users", "skland-sign": "calendar-check",
  "service-monitor": "activity", "webpage-monitor": "globe", "game-updates": "rss", "ai-summarizer": "file-text",
});
export function pluginIcon(item) {
  const id = typeof item === "string" ? item : item?.id;
  if (typeof item?.icon === "string" && SAFE_ICON_NAME.test(item.icon)) return item.icon;
  return id && Object.hasOwn(LEGACY_PLUGIN_ICONS, id) ? LEGACY_PLUGIN_ICONS[id] : "puzzle";
}

export function availableRoutes(installed) {
  const running = new Set(
    installed
      .filter((item) => item.active && !item.stopping)
      .map((item) => item.id),
  );
  const workspace = installed.find(
    (item) => item.id === "automation-workspace" && item.view,
  );
  const parts = (workspace?.version || "0").split(".").map(Number);
  const splitViews = parts[0] > 1 || (parts[0] === 1 &&
    (parts[1] > 2 || (parts[1] === 2 && parts[2] >= 5)));
  const gameUpdates = installed.find(
    (item) => item.id === "game-updates" && item.view && running.has(item.id),
  );
  const [major, minor, patch] = (gameUpdates?.version || "0").split(".").map(Number);
  const scopedNotices = major > 1 || (major === 1 && (minor > 0 || patch >= 2));
  return {
    overview: true,
    plugins: true,
    settings: true,
    about: true,
    game: Boolean(
      workspace && !splitViews &&
      ["miyoushe-account", "miyoushe-sign", "genshin-redeem"].some((id) =>
        running.has(id),
      ),
    ),
    accounts: Boolean(workspace && splitViews && running.has("miyoushe-account")),
    sign: Boolean(workspace && splitViews && running.has("miyoushe-sign")),
    redeem: Boolean(workspace && splitViews && running.has("genshin-redeem")),
    ai: Boolean(workspace && running.has("ai-checkin")),
    stats: Boolean(workspace),
    mail: Boolean(workspace && running.has("mail-delivery")),
    [DEFAULT_GAME_NOTICE]: scopedNotices,
    "skland/game-notices": scopedNotices,
  };
}
