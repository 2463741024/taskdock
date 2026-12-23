import { PlatformError } from '../errors.js';
import { codeartsAdapter } from './codearts.js';
import { minimaxAdapter } from './minimax.js';
import { qoderAdapter } from './qoder.js';
import { traeAdapter } from './trae.js';
import type { PlatformAdapter, ProviderId, VariantMeta } from './types.js';
import { workbuddyAdapter } from './workbuddy.js';
import { zcodeAdapter } from './zcode.js';

export const adapters: Record<ProviderId, PlatformAdapter> = {
  qoder: qoderAdapter,
  zcode: zcodeAdapter,
  minimax: minimaxAdapter,
  trae: traeAdapter,
  workbuddy: workbuddyAdapter,
  codearts: codeartsAdapter,
};

export function getAdapter(provider: ProviderId): PlatformAdapter {
  const a = Object.hasOwn(adapters, provider) ? adapters[provider] : undefined;
  if (!a) throw new PlatformError('UNSUPPORTED', '不支持的平台');
  return a;
}

export function getVariant(provider: ProviderId, variant: string): VariantMeta {
  const v = findVariant(provider, variant);
  if (!v) throw new PlatformError('UNSUPPORTED', '不支持的平台档位');
  return v;
}

export function findVariant(provider: ProviderId, variant: string): VariantMeta | undefined {
  return Object.hasOwn(adapters, provider) ? adapters[provider].variants.find((x) => x.id === variant) : undefined;
}

/** 供前端展示的平台/档位清单。 */
export function catalog(): { id: ProviderId; variants: VariantMeta[] }[] {
  return Object.values(adapters).map((a) => ({ id: a.id, variants: a.variants }));
}

export * from './types.js';
