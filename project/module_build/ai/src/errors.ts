export type ErrorCode =
  | 'HOST_NOT_ALLOWED'
  | 'NETWORK'
  | 'AUTH_EXPIRED'
  | 'RATE_LIMITED'
  | 'FORBIDDEN'
  | 'FORMAT'
  | 'HTTP_ERROR'
  | 'BUSINESS_REJECTED'
  | 'IDENTITY_MISMATCH'
  | 'UNSUPPORTED';

/** 平台/业务错误：code 供调度与 UI 分支，message 为脱敏后的中文用户提示。 */
export class PlatformError extends Error {
  constructor(
    public code: ErrorCode,
    message: string,
  ) {
    super(message);
    this.name = 'PlatformError';
  }
}