// AstrBot 专用适配，仅在插件复制的主仓静态页面中加载。
const bridge = window.AstrBotPluginView;
const generation = "@generation@";
const ready = bridge ? bridge.ready() : Promise.reject(new Error("请从 AstrBot 后台打开股票助手"));
const post = async (endpoint, body) => { await ready; return bridge.apiPost(endpoint, { ...body, generation }); };
const subscriptions = new Set();
window.StockRobotTransport = {
  async fetch(path, options = {}) {
    const result = await post("web/request", {
      path, method: options.method || "GET",
      body: options.body ? JSON.parse(options.body) : undefined,
    });
    return new Response(JSON.stringify(result.payload), { status: result.status_code,
      headers: { "Content-Type": "application/json" } });
  },
  async download(path) {
    await ready;
    return bridge.download("web/download", { path, generation });
  },
  async consumeSSE(path, body, handlers, signal) {
    if (signal?.aborted) throw new DOMException("已取消", "AbortError");
    const { ticket } = await post("web/prepare", body);
    let subscription;
    let settled = false;
    let abort;
    try {
      await new Promise((resolve, reject) => {
        const finish = (error) => {
          if (settled) return;
          settled = true;
          error ? reject(error) : resolve();
        };
        abort = () => finish(new DOMException("已取消", "AbortError"));
        signal?.addEventListener("abort", abort, { once: true });
        if (signal?.aborted) { abort(); return; }
        bridge.subscribeSSE(`web/stream/${ticket}`, {
          onMessage(event) {
            try {
              const item = typeof event.parsed === "object" ? event.parsed : JSON.parse(event.raw);
              handlers[item.type]?.(item);
              if (item.type === "done") finish();
            } catch (error) { finish(error); }
          },
          onClose() { finish(new Error("回复连接已结束，请查看历史记录或重试")); },
          onError() { finish(new Error("回复连接中断，请稍后重试")); },
        }).then((id) => {
          subscription = id;
          if (settled) bridge.unsubscribeSSE(id).catch(console.error);
          else subscriptions.add(id);
        }, finish);
      });
    } finally {
      signal?.removeEventListener("abort", abort);
      if (subscription) {
        subscriptions.delete(subscription);
        await bridge.unsubscribeSSE(subscription).catch(console.error);
      }
    }
  },
};
window.addEventListener("pagehide", () => {
  for (const id of subscriptions) bridge.unsubscribeSSE(id).catch(console.error);
  subscriptions.clear();
});
