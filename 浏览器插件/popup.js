const $ = (s) => document.querySelector(s);

let pollTimer = null;
let lastState = null;

async function send(msg) {
  try {
    return await chrome.runtime.sendMessage(msg);
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}

function fmtBytes(n) {
  n = n || 0;
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + u[i];
}

async function currentTabUrl() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    return (tab && tab.url) || "";
  } catch (e) {
    return "";
  }
}

function setInfo(html) {
  const el = $("#info");
  if (!html) { el.classList.add("hidden"); el.innerHTML = ""; return; }
  el.classList.remove("hidden");
  el.innerHTML = html;
}

function setStatus(text, pct) {
  $("#status").textContent = text;
  if (typeof pct === "number") $("#bar-fill").style.width = Math.max(0, Math.min(100, pct)) + "%";
}

async function detect(url) {
  if (!url) { setInfo(""); return; }
  setInfo("解析中…");
  const r = await send({ type: "detect", url });
  if (!r || !r.ok) { setInfo(`<b>无法解析</b>\n${(r && r.error) || "未知错误"}`); return; }
  const lines = [
    `<b>${r.title || "(无标题)"}</b>`,
    `平台：${r.platform}`,
    `照片：${r.total} 张，分组：${r.groups.length} 个`,
  ];
  if (r.groups.length > 1 && r.groups.length <= 12) {
    lines.push("分组：" + r.groups.map(g => `${g.name}(${g.count})`).join("、"));
  }
  setInfo(lines.join("\n"));
}

async function start() {
  const url = $("#url").value.trim();
  if (!url) { setStatus("请先粘贴链接"); return; }
  const opts = {
    group: $("#group").value,
    limit: parseInt($("#limit").value || "0", 10) || 0,
  };
  $("#btn-start").disabled = true;
  setStatus("正在读取照片列表…", 0);
  const r = await send({ type: "start", url, opts });
  if (!r || !r.ok) {
    $("#btn-start").disabled = false;
    setStatus("启动失败：" + ((r && r.error) || "未知错误"));
    return;
  }
  setStatus(`开始下载：${r.title} · ${r.total} 张 · 约 ${fmtBytes(r.totalBytes)}`, 0);
  startPolling();
}

async function stop() {
  await send({ type: "stop" });
  setStatus("正在暂停…");
}

function render(p) {
  if (!p) { setStatus("就绪"); return; }
  const done = (p.ok || 0) + (p.fail || 0);
  const total = p.total || 0;
  const pct = total ? (done / total) * 100 : 0;
  const speedTxt = `${done}/${total}`;
  if (p.state === "running") {
    setStatus(`${speedTxt} · 成功 ${p.ok} · 失败 ${p.fail} · ${fmtBytes(p.bytes)}`, pct);
  } else if (p.state === "done") {
    setStatus(`完成：${p.ok} 张 · 失败 ${p.fail} · ${fmtBytes(p.bytes)}`, 100);
  } else if (p.state === "paused" || p.state === "stopped") {
    setStatus(`已暂停：${speedTxt}（再次点「开始下载」会继续）`, pct);
  }
  lastState = p.state;
  $("#btn-stop").disabled = p.state !== "running";
  $("#btn-start").disabled = p.state === "running";
}

async function poll() {
  const r = await send({ type: "status" });
  if (r && r.ok) render(r.progress);
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(poll, 1000);
}

async function init() {
  const url = await currentTabUrl();
  if (url && /photoplus\.cn|xxpie\.com|pailixiang\.com|alltuu\.com/i.test(url)) {
    $("#url").value = url;
    detect(url);
  }
  const r = await send({ type: "status" });
  if (r && r.ok) render(r.progress);
  startPolling();
}

$("#btn-current").addEventListener("click", async () => {
  const url = await currentTabUrl();
  if (!url) { setStatus("读不到当前标签页地址，请手动粘贴"); return; }
  $("#url").value = url;
  detect(url);
});

$("#btn-detect").addEventListener("click", () => detect($("#url").value.trim()));
$("#btn-start").addEventListener("click", start);
$("#btn-stop").addEventListener("click", stop);
$("#url").addEventListener("change", () => detect($("#url").value.trim()));

init();
