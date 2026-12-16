// Browser companion for workbench_sdk.py. Only the app's opaque handle lives in memory.
const api = "/api/v1/auth/workbench";

export function createWorkbenchSDK({
  landing = "/", failure = "/?error=workbench", namespace = "workbench",
  frameHeader = "X-Workbench-Frame", apiPath = "/api/",
} = {}) {
  const pending = namespace + ".pending";
  const marker = namespace + ".frame";
  let key = "";
  let stop = () => {};
  const embedded = () => window.parent !== window;
  const redirect = (path) => window.location.replace(path);

  function clear() {
    stop();
    key = "";
    if (embedded() && location.protocol === "http:") {
      sessionStorage.removeItem(marker);
      sessionStorage.removeItem(pending);
    }
  }

  function headers(path) {
    if (!key || !embedded()) return {};
    const target = new URL(path, location.href);
    return target.origin === location.origin && target.pathname.startsWith(apiPath)
      ? { [frameHeader]: key } : {};
  }

  async function request(path, options = {}) {
    const target = new URL(path, location.href);
    if (target.origin !== location.origin || !target.pathname.startsWith(apiPath)) {
      throw new Error("工作台会话只允许访问本应用 API");
    }
    const values = new Headers(options.headers);
    for (const [name, value] of Object.entries(headers(target))) values.set(name, value);
    return fetch(target, { ...options, headers: values, credentials: "same-origin", redirect: "error" });
  }

  async function json(path, body, signal) {
    const options = body === undefined ? { signal } : {
      method: "POST", signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    };
    const response = await request(api + path, options);
    if (!response.ok) throw Object.assign(new Error("工作台请求失败"), { status: response.status });
    return response.status === 204 ? null : response.json();
  }

  async function prepare({ post = json, navigate, replace = redirect } = {}) {
    if (location.protocol !== "http:") return true;
    const starting = location.pathname === landing &&
      (landing !== "/" || location.hash === "#start" || location.hash.startsWith("#resume="));
    if (!embedded()) {
      if (starting) replace(api + "?window=1");
      return !starting;
    }
    if (location.pathname + location.search === failure) return true;
    try {
      if (!starting && (key || sessionStorage.getItem(marker) !== "1")) return true;
      if (starting && location.hash.startsWith("#resume=")) {
        const ticket = location.hash.slice("#resume=".length);
        history.replaceState(history.state, "", landing);
        const proof = sessionStorage.getItem(pending);
        sessionStorage.removeItem(pending);
        if (!proof || !/^[A-Za-z0-9_-]{32}$/.test(ticket)) throw new Error("内嵌登录已过期");
        const result = await post("/frame/finish", { proof, ticket });
        if (!result.sessionKey || !result.route) throw new Error("内嵌会话无效");
        key = result.sessionKey;
        sessionStorage.setItem(marker, "1");
        if (navigate) await navigate(result.route);
        return true;
      }
      const data = await post("/frame/start", {});
      sessionStorage.setItem(pending, data.proof);
      replace(data.url);
    } catch {
      key = "";
      replace(failure);
    }
    return false;
  }

  function watchProjects({ origin, load, changed, expired, failed }) {
    stop();
    const parent = window.parent;
    const controller = new AbortController();
    const { signal } = controller;
    let busy = false;
    let queued = false;
    async function sync() {
      if (signal.aborted) return;
      if (busy) {
        queued = true;
        return;
      }
      busy = true;
      try {
        const data = await load(signal);
        if (!signal.aborted && !queued) changed(data);
      } catch (error) {
        if (signal.aborted) return;
        if ((error?.response?.status ?? error?.status) === 401) {
          clear();
          expired();
        } else if (!queued) failed?.(error);
      } finally {
        busy = false;
        if (queued && !signal.aborted) {
          queued = false;
          void sync();
        }
      }
    }
    function onMessage(event) {
      if (event.origin !== origin || event.source !== parent) return;
      if (event.data === "elex:project-changed" || event.data?.type === "elex:project-changed") {
        void sync();
      }
    }
    function onFocus() {
      if (document.visibilityState === "visible") void sync();
    }
    if (embedded()) {
      window.addEventListener("message", onMessage, { signal });
    } else {
      window.addEventListener("focus", onFocus, { signal });
      document.addEventListener("visibilitychange", onFocus, { signal });
      const timer = window.setInterval(onFocus, 60000);
      signal.addEventListener("abort", () => window.clearInterval(timer), { once: true });
    }
    stop = () => controller.abort();
    return stop;
  }

  async function init({ onProjectChanged, onExpired, onError } = {}) {
    if (location.pathname + location.search === failure) throw new Error("工作台登录失败，请重新打开应用");
    const returned = location.hash === "#workbench-signed-in" || location.hash.startsWith("#resume=");
    if (location.hash === "#workbench-signed-in") {
      history.replaceState(history.state, "", location.pathname + location.search);
    }
    if (!(await prepare())) return null;
    const login = () => redirect(api);
    const load = (signal) => json("/me", undefined, signal);
    let context;
    try {
      context = await load();
    } catch (error) {
      if (error.status !== 401) throw error;
      clear();
      if (returned) throw new Error("工作台会话不可用，请从工作台重新打开应用");
      login();
      return null;
    }
    let current = context.user.current_project?.id;
    watchProjects({
      origin: context.workbenchOrigin, load, expired: onExpired || login, failed: onError,
      changed: ({ user }) => {
        if (user.current_project?.id === current) return;
        current = user.current_project?.id;
        onProjectChanged?.(user.current_project ?? null);
      },
    });
    return context.user;
  }

  async function logout() {
    await json("/logout", {});
    clear();
  }

  return { init, prepare, headers, fetch: request, watchProjects, clear, logout };
}

export const WorkbenchSDK = createWorkbenchSDK();
