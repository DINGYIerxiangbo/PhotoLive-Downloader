/* 在支持的照片直播页面右下角放一个「下载原图」按钮 */
(function () {
  if (window.__photoLiveBtn) return;
  const host = location.host;
  if (!/photoplus\.cn|xxpie\.com|pailixiang\.com|alltuu\.com/i.test(host)) return;

  const btn = document.createElement("button");
  btn.id = "__photolive_dl_btn";
  btn.textContent = "⬇ 下载原图";
  Object.assign(btn.style, {
    position: "fixed", right: "18px", bottom: "88px", zIndex: 2147483000,
    padding: "10px 16px", borderRadius: "22px", border: "none",
    background: "#2563eb", color: "#fff", fontSize: "14px", fontWeight: "600",
    boxShadow: "0 6px 20px rgba(37,99,235,.45)", cursor: "pointer",
    fontFamily: "Microsoft YaHei UI, system-ui, sans-serif",
  });

  let busy = false;

  btn.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    btn.textContent = "读取列表中…";
    try {
      const res = await chrome.runtime.sendMessage({
        type: "start",
        url: location.href,
        opts: { group: "auto", limit: 0 },
        tabId: null,
      });
      if (!res || !res.ok) {
        btn.textContent = "启动失败：" + ((res && res.error) || "未知错误");
        setTimeout(() => { btn.textContent = "⬇ 下载原图"; busy = false; }, 4000);
        return;
      }
      btn.textContent = `下载中 0/${res.total}`;
    } catch (e) {
      btn.textContent = "启动失败";
      setTimeout(() => { btn.textContent = "⬇ 下载原图"; busy = false; }, 3000);
    }
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.type !== "progress") return;
    if (!busy) return;
    const done = (msg.ok || 0) + (msg.fail || 0);
    if (msg.state === "running") {
      btn.textContent = `下载中 ${done}/${msg.total}`;
    } else if (msg.state === "done") {
      btn.textContent = `完成 ${msg.ok} 张 ✓`;
      setTimeout(() => { btn.textContent = "⬇ 下载原图"; busy = false; }, 6000);
    } else if (msg.state === "paused" || msg.state === "stopped") {
      btn.textContent = `已暂停 ${done}/${msg.total}`;
      setTimeout(() => { btn.textContent = "⬇ 下载原图"; busy = false; }, 4000);
    }
  });

  function mount() {
    if (!document.body) return setTimeout(mount, 500);
    document.body.appendChild(btn);
  }
  window.__photoLiveBtn = true;
  mount();
})();
