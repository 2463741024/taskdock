// Structured check-in results consumed by the Python workbench and mail plugin.

export interface SummaryItem {
  id: number;
  name: string;
  provider: string;
  variant: string;
  uid: string;
  autoEnabled: boolean;
  accountStatus: string;
  journalStatus: string | null;
  amount: number | null;
  message: string | null;
  remaining: number | null;
}

export interface SummaryTotals {
  success: number;
  already: number;
  pending: number;
  failed: number;
  idle: number;
  notRun: number;
  income: number;
}

export interface DailySummary {
  day: string;
  items: SummaryItem[];
  totals: SummaryTotals;
}
