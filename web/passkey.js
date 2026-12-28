// 浏览器原生 WebAuthn（通行密钥 / Passkey）调用封装，零外部依赖。

export const isWeChatBrowser = () => /MicroMessenger/i.test(navigator.userAgent);

export const browserSupportsPasskey = () =>
  typeof window !== "undefined" &&
  typeof window.PublicKeyCredential === "function" &&
  Boolean(navigator.credentials?.create && navigator.credentials?.get);

function fromBase64Url(text) {
  const base64 = String(text).replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  const bin = atob(padded);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function toBase64Url(buffer) {
  if (!buffer) return "";
  const bytes = new Uint8Array(buffer);
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function friendlyError(err, mode) {
  const name = err?.name || "";
  if (name === "InvalidStateError") {
    return new Error("这台设备或系统钥匙串已经绑定过通行密钥了");
  }
  if (name === "NotAllowedError" || name === "AbortError") {
    return new Error(
      mode === "create"
        ? "已取消，或未通过面容/指纹/锁屏验证"
        : "已取消，或当前设备没有这个域名的通行密钥"
    );
  }
  if (name === "SecurityError") {
    return new Error("当前网址无法调用通行密钥，请通过受信任的 HTTPS 域名访问");
  }
  if (name === "NotSupportedError") {
    return new Error("当前浏览器不支持通行密钥，请换用 Safari、Chrome 或 Edge");
  }
  return new Error(err?.message || "通行密钥验证未完成，请重试");
}

export async function createPasskeyCredential(options) {
  if (!browserSupportsPasskey()) {
    throw new Error("当前浏览器或访问地址不支持通行密钥，请通过 HTTPS 域名并用系统浏览器打开");
  }
  const publicKey = {
    ...options,
    challenge: fromBase64Url(options.challenge),
    user: {
      ...options.user,
      id: fromBase64Url(options.user.id),
    },
    excludeCredentials: (options.excludeCredentials || []).map((item) => ({
      ...item,
      id: fromBase64Url(item.id),
    })),
  };
  let cred;
  try {
    cred = await navigator.credentials.create({ publicKey });
  } catch (err) {
    throw friendlyError(err, "create");
  }
  if (!cred) throw new Error("未创建通行密钥，请重试");
  const resp = cred.response;
  const id = toBase64Url(cred.rawId);
  return {
    id,
    rawId: id,
    type: cred.type,
    response: {
      clientDataJSON: toBase64Url(resp.clientDataJSON),
      attestationObject: toBase64Url(resp.attestationObject),
      transports: typeof resp.getTransports === "function" ? resp.getTransports() : [],
    },
  };
}

export async function getPasskeyAssertion(options) {
  if (!browserSupportsPasskey()) {
    throw new Error("当前浏览器或访问地址不支持通行密钥，请通过 HTTPS 域名并用系统浏览器打开");
  }
  const publicKey = {
    ...options,
    challenge: fromBase64Url(options.challenge),
  };
  if (options.allowCredentials) {
    publicKey.allowCredentials = options.allowCredentials.map((item) => ({
      ...item,
      id: fromBase64Url(item.id),
    }));
  }
  let cred;
  try {
    cred = await navigator.credentials.get({ publicKey });
  } catch (err) {
    throw friendlyError(err, "get");
  }
  if (!cred) throw new Error("未完成通行密钥验证，请重试");
  const resp = cred.response;
  const id = toBase64Url(cred.rawId);
  return {
    id,
    rawId: id,
    type: cred.type,
    response: {
      clientDataJSON: toBase64Url(resp.clientDataJSON),
      authenticatorData: toBase64Url(resp.authenticatorData),
      signature: toBase64Url(resp.signature),
      userHandle: resp.userHandle ? toBase64Url(resp.userHandle) : "",
    },
  };
}
