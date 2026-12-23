/** 北京时间（UTC+8）的"日"，与容器 TZ 无关。 */
export function beijingParts(now: Date = new Date()): { day: string; hour: number; minute: number } {
  const shifted = new Date(now.getTime() + 8 * 3600_000);
  return {
    day: shifted.toISOString().slice(0, 10),
    hour: shifted.getUTCHours(),
    minute: shifted.getUTCMinutes(),
  };
}

export function beijingDay(now?: Date): string {
  return beijingParts(now).day;
}

export function beijingTime(day: string, time: string): number {
  return Date.parse(`${day}T${time}:00+08:00`);
}

export function scheduledAfterDay(day: string, nextRunAt: number | null | undefined): boolean {
  return nextRunAt != null && nextRunAt >= beijingTime(day, '00:00') + 86_400_000;
}

export function numeric(v: unknown): number | null {
  if (v === null || v === undefined || v === '' || typeof v === 'boolean') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** 秒/毫秒时间戳或日期字符串 → ISO；无法识别返回 null。 */
export function iso(v: unknown): string | null {
  if (!v) return null;
  const n = Number(v);
  const d = Number.isFinite(n) ? new Date(n < 1e11 ? n * 1000 : n) : new Date(v as string);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}
