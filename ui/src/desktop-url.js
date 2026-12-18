export function desktopUrl(value) {
  const raw = value.trim();
  if (!raw || raw.length > 2048 || /[\s\\?#@]/.test(raw) || raw.startsWith("/") || /^[a-z][\w+.-]*:\/\//i.test(raw) && !/^https?:\/\//i.test(raw)) {
    throw new Error("请输入主机名或 HTTPS 地址，不能包含登录信息、查询参数或片段。");
  }
  if (/^[a-z][\w+.-]*:/i.test(raw) && !/^https?:\/\//i.test(raw) && !/^[^/:]+:\d+(?:\/|$)/.test(raw)) {
    throw new Error("请输入 HTTPS 地址或主机名和端口号。");
  }
  const absolute = /^https?:\/\//i.test(raw) ? raw : "https://" + raw;
  const authority = absolute.split("://")[1].split("/")[0];
  if (!authority || /%|:$/.test(authority)) throw new Error("主机名或端口无效。");
  const url = new URL(absolute);
  if (url.origin === location.origin || url.username || url.password || url.port === "0") {
    throw new Error("请填写 Xpra 的网页地址。");
  }
  if (url.protocol !== "https:" && !(url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) {
    throw new Error("远程桌面需要 HTTPS。只有本机回环地址可使用 HTTP。");
  }
  if (/(?:password|passwd|token|secret|authorization)\s*=/i.test(decodeURIComponent(url.pathname)) || url.href.length > 2048) {
    throw new Error("地址过长或包含登录信息，请检查后重试。");
  }
  return url;
}
