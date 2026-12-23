import crypto from 'node:crypto';

export interface Vault {
  seal(plaintext: string, aad: string): string;
  open(envelope: string, aad: string): string;
}

/** AES-256-GCM 信封加密：v1.<iv>.<tag>.<ct>（base64url），AAD 绑定记录身份。 */
export function createVault(masterKey: Buffer): Vault {
  if (masterKey.length !== 32) throw new Error('masterKey 必须为 32 字节');
  return {
    seal(plaintext, aad) {
      const iv = crypto.randomBytes(12);
      const cipher = crypto.createCipheriv('aes-256-gcm', masterKey, iv, { authTagLength: 16 });
      cipher.setAAD(Buffer.from(aad, 'utf8'));
      const ct = Buffer.concat([cipher.update(plaintext, 'utf8'), cipher.final()]);
      const tag = cipher.getAuthTag();
      return `v1.${iv.toString('base64url')}.${tag.toString('base64url')}.${ct.toString('base64url')}`;
    },
    open(envelope, aad) {
      const parts = envelope.split('.');
      if (parts.length !== 4 || parts[0] !== 'v1') throw new Error('凭据信封格式无效');
      const [, ivB64, tagB64, ctB64] = parts;
      const decipher = crypto.createDecipheriv('aes-256-gcm', masterKey, Buffer.from(ivB64, 'base64url'), {
        authTagLength: 16,
      });
      decipher.setAAD(Buffer.from(aad, 'utf8'));
      decipher.setAuthTag(Buffer.from(tagB64, 'base64url'));
      return Buffer.concat([decipher.update(Buffer.from(ctB64, 'base64url')), decipher.final()]).toString('utf8');
    },
  };
}