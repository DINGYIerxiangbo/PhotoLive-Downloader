/* ==========================================================================
 * 照片直播原图下载器 - 后台服务（MV3 Service Worker）
 * 支持：PhotoPlus 图片直播 / 享像派 xxpie / 拍立享 pailixiang / 喔图 alltuu
 * 下载：chrome.downloads，按「活动/日期/原文件名」落盘，重名自动 (2)(3)
 * ========================================================================== */

const CONCURRENCY = 4;
const JOB_KEY = "job";
const PROG_KEY = "progress";
const ALARM_NAME = "photolive-keepalive";

let running = false;          // 当前是否已有 runJob 在跑
let currentAdapter = null;    // 保留适配器实例，便于刷新过期链接

/* ------------------------------ MD5 ------------------------------ */
function md5(input) {
  const data = new TextEncoder().encode(input);
  const len = data.length;
  const bitLen = len * 8;
  const total = (((len + 8) >> 6) + 1) << 6;
  const padded = new Uint8Array(total);
  padded.set(data);
  padded[len] = 0x80;
  const dv = new DataView(padded.buffer);
  dv.setUint32(total - 8, bitLen >>> 0, true);
  dv.setUint32(total - 4, Math.floor(bitLen / 4294967296), true);

  const s = [7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21];
  const K = new Int32Array(64);
  for (let i = 0; i < 64; i++) K[i] = Math.floor(Math.abs(Math.sin(i + 1)) * 4294967296) | 0;

  let a0 = 0x67452301, b0 = 0xefcdab89, c0 = 0x98badcfe, d0 = 0x10325476;
  const M = new Int32Array(16);
  for (let off = 0; off < total; off += 64) {
    for (let i = 0; i < 16; i++) M[i] = dv.getInt32(off + i * 4, true);
    let A = a0, B = b0, C = c0, D = d0;
    for (let i = 0; i < 64; i++) {
      let F, g;
      if (i < 16) { F = (B & C) | (~B & D); g = i; }
      else if (i < 32) { F = (D & B) | (~D & C); g = (5 * i + 1) & 15; }
      else if (i < 48) { F = B ^ C ^ D; g = (3 * i + 5) & 15; }
      else { F = C ^ (B | ~D); g = (7 * i) & 15; }
      F = (F + A + K[i] + M[g]) | 0;
      A = D; D = C; C = B;
      B = (B + ((F << s[i]) | (F >>> (32 - s[i])))) | 0;
    }
    a0 = (a0 + A) | 0; b0 = (b0 + B) | 0; c0 = (c0 + C) | 0; d0 = (d0 + D) | 0;
  }
  const out = new DataView(new ArrayBuffer(16));
  out.setInt32(0, a0, true); out.setInt32(4, b0, true);
  out.setInt32(8, c0, true); out.setInt32(12, d0, true);
  let hex = "";
  for (let i = 0; i < 16; i++) hex += out.getUint8(i).toString(16).padStart(2, "0");
  return hex;
}

/* ------------------------------ 工具 ------------------------------ */
function safeName(s, max = 70, dft = "未命名活动") {
  s = String(s == null ? "" : s)
    .replace(/[\r\n]+/g, " ")
    .replace(/[<>:"/\\|?*\x00-\x1f]/g, "_")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^[. ]+/, "")
    .replace(/[. ]+$/, "");
  if (!s) s = dft;
  s = s.slice(0, max).replace(/[. ]+$/, "");
  return s || dft;
}

function safeFile(name, max = 100) {
  name = String(name || "").split(/[\\/]/).pop();
  const i = name.lastIndexOf(".");
  let stem = i > 0 ? name.slice(0, i) : name;
  let ext = i > 0 ? name.slice(i) : ".jpg";
  ext = (ext.replace(/[^A-Za-z0-9.]/g, "") || ".jpg").slice(0, 10);
  if (ext === ".") ext = ".jpg";
  return safeName(stem, max, "photo") + ext;
}

function normalizeAlbum(name, refDate) {
  const m = String(name || "").trim().match(/^(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?$/);
  if (!m) return name;
  const mo = +m[1], d = +m[2];
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return name;
  const year = (refDate || "").slice(0, 4) || String(new Date().getFullYear());
  return `${year}-${String(mo).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}

function dateOf(v) {
  if (v == null || v === "") return "";
  if (typeof v === "number") {
    const d = new Date(v * 1000);
    if (isNaN(d)) return "";
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  const m = String(v).match(/(\d{4})-(\d{2})-(\d{2})/);
  return m ? `${m[1]}-${m[2]}-${m[3]}` : "";
}

function qv(v) {
  if (typeof v === "boolean") return v ? "true" : "false";
  return String(v);
}

async function fetchJson(url, opts) {
  const r = await fetch(url, opts);
  const text = await r.text();
  try { return JSON.parse(text); } catch (e) {
    throw new Error("接口返回异常：" + text.slice(0, 80));
  }
}

/* --------------------------- 平台一：PhotoPlus --------------------------- */
function createPhotoplus(url) {
  const m = url.match(/\/live\/(?:pc\/)?(\d+)/) || url.match(/activityNo=(\d+)/);
  if (!m) throw new Error("无法识别 PhotoPlus 活动号");
  const activityNo = m[1];
  const SECRET = "laxiaoheiwu";
  const PAGE = 200;
  const api = {
    platform: "PhotoPlus 图片直播",
    home: "https://live.photoplus.cn",
    url,
    title: "",
    total: 0,
    groups: [],
    preferAlbum: true,
    source: "album",

    sign(path, params) {
      const t = Date.now();
      const p = {};
      for (const [k, v] of Object.entries(params)) if (v !== null && v !== undefined) p[k] = v;
      const full = Object.assign({}, p, { _t: t });
      const raw = Object.keys(full).sort().map(k => `${k}=${qv(full[k])}`).join("&");
      const q = new URLSearchParams();
      for (const k of Object.keys(p)) q.append(k, qv(p[k]));
      q.append("_t", String(t));
      q.append("_s", md5(raw + SECRET));
      return this.home + path + "?" + q.toString();
    },

    async get(path, params) {
      const j = await fetchJson(this.sign(path, params), { headers: { "Accept": "application/json" } });
      if (!j || !j.success) throw new Error((j && j.message) || "接口错误");
      return j.result;
    },

    async load() {
      const detail = (await this.get("/live/detail", { activityNo: activityNo })) || {};
      this.title = safeName(detail.name || "");
      const albums = (await this.get("/album/albums", { activityNo: +activityNo, count: 1000, albumType: 2 })) || [];
      this.groups = albums.map(a => ({ id: String(a.album_id), name: safeName(a.name || "", 40), count: a.pic_num || 0 }));
      const head = (await this.get("/pic/list", {
        activityNo: +activityNo, key: "", isNew: false, count: 1, page: 1, size: 1,
      })) || {};
      this.total = +head.pics_total || 0;
      const sum = this.groups.reduce((a, g) => a + g.count, 0);
      if (!this.groups.length || (this.total && sum !== this.total)) {
        this.source = "list";
        this.preferAlbum = false;
        this.groups = [{ id: "ALL", name: "", count: this.total }];
      }
    },

    async fetchGroup(g, limit) {
      const out = [];
      if (this.source === "album") {
        for (let page = 1; ; page++) {
          const res = (await this.get("/album/one", {
            activityNo: +activityNo, albumId: +g.id, count: PAGE, page, size: PAGE,
          })) || {};
          const pics = res.pics || [];
          if (!pics.length) break;
          for (const p of pics) {
            out.push(this.toPhoto(p, g.name));
            if (limit && out.length >= limit) return out;
          }
          if (pics.length < PAGE) break;
        }
      } else {
        for (let page = 1; ; page++) {
          const res = (await this.get("/pic/list", {
            activityNo: +activityNo, key: "", isNew: false, count: 1000, page, size: 1000,
          })) || {};
          const pics = res.pics_array || [];
          if (!pics.length) break;
          for (const p of pics) {
            out.push(this.toPhoto(p, ""));
            if (limit && out.length >= limit) return out;
          }
          if (pics.length < 1000) break;
        }
      }
      return out;
    },

    toPhoto(p, group) {
      let u = p.origin_img || p.big_img || "";
      if (u.startsWith("//")) u = "https:" + u;
      const raw = p.pic_name || u.split("/").pop().split("~")[0];
      return {
        uid: String(p.id || u), url: u, size: +(p.pic_size || 0),
        name: safeFile(raw), date: dateOf(p.create_time), group: group || "", shooter: p.camer || "",
      };
    },

    async refresh() {
      // 重新拉列表，返回 uid -> 新链接
      const map = new Map();
      for (const g of this.groups) {
        const list = await this.fetchGroup(g, 0);
        for (const p of list) map.set(p.uid, p.url);
      }
      return map;
    },
  };
  return api;
}

/* ----------------------------- 平台二：享像派 ----------------------------- */
function createXxpie(url) {
  const q = new URL(url).searchParams;
  let albumId = "";
  for (const k of ["id", "album_id", "albumId", "taskId", "shoot_task_id", "shootTaskId"]) {
    if (q.get(k)) { albumId = q.get(k); break; }
  }
  if (!albumId) {
    const m = url.match(/\/album\/([0-9a-zA-Z]{16,40})/);
    if (m) albumId = m[1];
  }
  if (!albumId) throw new Error("无法识别享像派相册号");
  const PAGE = 500;
  const api = {
    platform: "享像派 xxpie",
    home: "https://www.xxpie.com",
    apiBase: "https://int.xxpie.com/api/pm/",
    url,
    title: "",
    total: 0,
    groups: [],
    preferAlbum: false,

    async get(path, params) {
      const p = Object.assign({ platform: "H5" }, params);
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(p)) qs.append(k, qv(v));
      const j = await fetchJson(this.apiBase + path + "?" + qs.toString(), { headers: { "Accept": "application/json" } });
      if (!j || (j.code !== 0 && j.code !== "0")) throw new Error((j && j.code) || "接口错误");
      return j.result || {};
    },

    async load() {
      const info = (await this.get("queryAlbumStyleH5", { album_id: albumId })).info || {};
      this.title = safeName(info.album_name || "");
      const sub = await this.get("querySubAlbumPhotoInfo", { album_id: albumId });
      this.total = +sub.photo_count || 0;
      const subs = (sub.taskSubs || []).filter(s => s.album_sub_id !== "ALL" && s.album_sub_id !== "" && (+s.total_photos || 0) > 0);
      if (subs.length >= 2) {
        this.groups = subs.map(s => ({ id: String(s.album_sub_id), name: safeName(s.task_sub_name || "", 40), count: +s.total_photos || 0 }));
        this.preferAlbum = true;
      } else {
        this.groups = [{ id: "ALL", name: "", count: this.total }];
      }
    },

    async fetchGroup(g, limit) {
      const out = [];
      for (let page = 1; ; page++) {
        const res = (await this.get("queryAlbumItemsPgByDefaultSort", {
          album_id: albumId, page_no: page, page_size: PAGE, sub_album_id: g.id, no_watermark: "",
        })) || {};
        const photos = res.photos || [];
        if (!photos.length) break;
        for (const p of photos) {
          out.push(this.toPhoto(p, g.name));
          if (limit && out.length >= limit) return out;
        }
        if (photos.length < PAGE) break;
      }
      return out;
    },

    toPhoto(p, group) {
      const u = p.url_origin || p.url_large1920 || p.url_large || "";
      const shooter = (p.photographer && p.photographer.nick_name) || "";
      const taken = p.record_time || p.upload_time || "";
      return {
        uid: String(p.gallery_ossobject_id || p.object_key || u), url: u,
        size: +(p.file_size || 0), name: safeFile(p.file_name || "photo.jpg"),
        date: dateOf(taken), group: group || "", shooter,
      };
    },

    async refresh() {
      const map = new Map();
      for (const g of this.groups) {
        const list = await this.fetchGroup(g, 0);
        for (const p of list) map.set(p.uid, p.url);
      }
      return map;
    },
  };
  return api;
}

/* ----------------------------- 平台三：拍立享 ----------------------------- */
function createPailixiang(url) {
  const m = url.match(/album_ia(\d+)\.html/i) || url.match(/\/album\/a?(\d{6,})/i);
  if (!m) throw new Error("无法识别拍立享相册号");
  const code = m[1];
  const APP_KEY = "1e3a58fb24de413c9873542fc5667a25";
  const PAGE = 80;
  const api = {
    platform: "拍立享 pailixiang",
    home: "https://live.pailixiang.com",
    apiBase: "https://mapi.pailixiang.com/plx",
    url,
    title: "",
    total: 0,
    groups: [],
    preferAlbum: false,
    internalId: "",

    signed(payload) {
      const digits = [0, 1, 2].map(() => Math.floor(Math.random() * 10));
      const chars = APP_KEY.split("");
      for (const d of digits) if (d + 15 < chars.length) chars[d + 15] = chars[d];
      const p = Object.assign({}, payload, {
        tt: "", ct: 0, cv: "189", lang: "cn", pid: "albumview",
        ak: digits.join("") + chars.join(""),
        OptTime: new Date().toISOString().replace("T", " ").slice(0, 19),
      });
      return p;
    },

    async post(path, payload) {
      const body = JSON.stringify(this.signed(payload));
      const j = await fetchJson(this.apiBase + path, {
        method: "POST",
        headers: { "Content-Type": "application/json;charset=utf-8", "Accept": "application/json" },
        body,
      });
      if (!j || j.Code !== 0) throw new Error((j && j.Msg) || "接口错误");
      return j;
    },

    async load() {
      const v = await this.post("/WapAbm/AlbumGetView", {
        ID: code, AccessType: "1", SourceType: null, Nw: null, ClientType: 0,
      });
      const ent = (v.Data && v.Data.Entity) || null;
      if (!ent) throw new Error("相册不存在、已删除或需要访问权限");
      this.internalId = String(ent.ID || "");
      this.title = safeName(ent.Name || "拍立享相册");
      const head = await this.search(1, 1);
      this.total = +head.TotalCount || 0;
      this.groups = [{ id: "ALL", name: "", count: this.total }];
    },

    async search(start, count) {
      return await this.post("/WapAbm/AlbumSearchPhoto", {
        AlbumID: this.internalId, GroupID: "", SearchType: 0, IsPayDownload: false,
        PhotoSortType: 0, IsNw: false, IsEmbed: false,
        StartIndex: start, SearchCount: count, SortType: 1,
      });
    },

    async fetchGroup(g, limit) {
      const out = [];
      let start = 1;
      for (;;) {
        const j = await this.search(start, PAGE);
        const data = j.Data || [];
        if (!data.length) break;
        for (const p of data) {
          out.push(this.toPhoto(p));
          if (limit && out.length >= limit) return out;
        }
        start += data.length;
        const total = +j.TotalCount || 0;
        if (data.length < PAGE || (total && out.length >= total)) break;
      }
      return out;
    },

    toPhoto(p) {
      const u = p.DownloadImageUrl || p.BigImageUrl || p.ImageUrl || "";
      return {
        uid: String(p.ID || u), url: u, size: +(p.FileSize || 0),
        name: safeFile(p.Name || p.FileName || "photo.jpg"),
        date: dateOf(p.ShootTime), group: "", shooter: p.CreateUserName || "",
      };
    },

    async refresh() {
      const map = new Map();
      for (const g of this.groups) {
        const list = await this.fetchGroup(g, 0);
        for (const p of list) map.set(p.uid, p.url);
      }
      return map;
    },
  };
  return api;
}

/* ------------------------------ 平台四：喔图 ------------------------------ */
function createAlltuu(url) {
  const m = url.match(/\/album\/([0-9A-Za-z]{8,40})/);
  if (!m) throw new Error("无法识别喔图相册号");
  const albumId = m[1];
  const HOME = "https://m.alltuu.com";
  const V4C = "https://v4c.alltuu.com";
  const CDN_KEY = "50f403a08b58841d319b92f0c10dbbd2";
  const PAGE = 60;
  const api = {
    platform: "喔图 alltuu",
    home: HOME,
    url,
    title: "",
    total: 0,
    groups: [],
    preferAlbum: false,
    secret: "",
    order: 0,
    fa: 0,
    photographers: {},
    referer: HOME + "/album/" + albumId + "/",

    async serverGet(path, params) {
      const ts = Date.now();
      const sp = Object.assign({ from: "100002", version: "0", token: "null", timestamp: ts }, params);
      const s = Object.keys(sp).sort().map(k => "/" + sp[k]).join("");
      const sig = md5(s);
      let u = HOME + path + "/v100002-" + ts + "-null-0-" + sig;
      const qs = Object.entries(params).map(([k, v]) => encodeURIComponent(k) + "=" + encodeURIComponent(String(v))).join("&");
      if (qs) u += "?" + qs;
      return await fetchJson(u, { headers: { "Accept": "application/json, text/plain, */*" } });
    },

    async cdnGet(path, params, extraQs) {
      const ts = Date.now();
      const hx = Math.floor(ts / 1000).toString(16);
      let e = path;
      for (const k of Object.keys(params).sort()) e += "/" + k + params[k];
      const md5h = md5(CDN_KEY + e + hx);
      let u = V4C + "/" + md5h + "/" + hx + e;
      if (extraQs) u += "?" + extraQs;
      return await fetchJson(u, { headers: { "Accept": "application/json, text/plain, */*" } });
    },

    check(j, path) {
      if (!j || typeof j !== "object") throw new Error(path + " 返回格式异常");
      if (j.e !== 0 && j.e !== "0" && j.e !== undefined && j.e !== null) throw new Error(path + " 失败：" + (j.m || j.e));
      return j;
    },

    async load() {
      const auth = await this.serverGet("/rest/fc/authority", { albumId });
      const data = (auth && auth.data) || {};
      this.secret = data.secret || "";
      if (!this.secret) throw new Error("喔图相册无法访问（需要密码、已删除或链接无效）");
      const ts = Date.now();
      const usJ = this.check(await this.cdnGet("/rest/v4o/us", { a: albumId, sk: this.secret },
        "t=" + (5000 * Math.floor(ts / 5000))), "/rest/v4o/us");
      const us = usJ.d || {};
      this.fa = us.fa || 0;
      const counts = us.s || {};
      const faJ = this.check(await this.cdnGet("/rest/v4c/fa", { a: albumId, sk: this.secret, t: String(this.fa) }),
        "/rest/v4c/fa").d || {};
      const alb = faJ.albumDTO || {};
      this.title = safeName(alb.title || "喔图相册");
      this.order = +alb.order || 0;
      this.photographers = {};
      for (const lst of [faJ.proDTOList || [], faJ.plannerProDTOList || []]) {
        for (const p of lst) if (p.usrId && p.nick) this.photographers[String(p.usrId)] = p.nick;
      }
      const seps = (faJ.seperateDTOList || []).filter(s => s.idEnc);
      this.groups = [];
      for (const s of seps) {
        const gid = String(s.idEnc);
        const cnt = +(((counts[gid] || {}).t) || 0);
        this.groups.push({ id: gid, name: safeName(s.name || "图片直播", 40), count: cnt });
      }
      let t0 = 0;
      for (const k of Object.keys(counts)) if (String(k) !== "0") t0 += +(counts[k].t || 0);
      if (!this.groups.length) this.groups = [{ id: "", name: "", count: t0 }];
      this.total = this.groups.reduce((a, g) => a + g.count, 0);
      if (!this.total) this.total = t0;
      this.preferAlbum = this.groups.filter(g => g.id).length >= 2;

      // 刷新用：记录每个 uid 对应哪一页位置，这里简化成按页重取
      this.sepIds = (seps.length ? seps.map(s => String(s.idEnc)) : [""]);
    },

    async fetchGroup(g, limit) {
      const out = [];
      let pc = "";
      const seen = new Set();
      for (;;) {
        const params = {
          a: albumId, s: g.id || "", o: this.order, t: Date.now(), v: "1",
          sk: this.secret, n: PAGE, pc, pd: "",
        };
        const j = this.check(await this.cdnGet("/rest/v4c/fplN", params), "/rest/v4c/fplN");
        const d = j.d || [];
        if (!d.length) break;
        for (const p of d) {
          const y = this.toPhoto(p, g.name);
          if (seen.has(y.uid)) continue;
          seen.add(y.uid);
          out.push(y);
          if (limit && out.length >= limit) return out;
        }
        const next = String((d[d.length - 1] || {}).pc || "");
        if (!next || next === pc) break;
        pc = next;
      }
      return out;
    },

    toPhoto(p, group) {
      const u = p.ol || p.bl || p.url1920 || "";
      let name = p.n || "";
      if (!name) {
        name = (u.split("?")[0].split("/").pop() || "photo.jpg");
        if (name.indexOf(".") < 0) name += ".jpg";
      }
      let taken = "";
      const ms = p.time || p.uploadTime;
      if (ms) {
        const d = new Date(+ms);
        if (!isNaN(d)) {
          taken = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ` +
            `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
        }
      }
      return {
        uid: String(p.id || u), url: u, size: Math.round(+(p.os || 0)),
        name: safeFile(name),
        date: dateOf(taken),
        group: group || "",
        shooter: this.photographers[String(p.pguid || "")] || "",
      };
    },

    async refresh() {
      const map = new Map();
      for (const g of this.groups) {
        const list = await this.fetchGroup(g, 0);
        for (const p of list) map.set(p.uid, p.url);
      }
      return map;
    },
  };
  return api;
}

/* ------------------------------ 适配器路由 ------------------------------ */
const PLATFORMS = [
  { re: /photoplus\.cn/i, make: createPhotoplus },
  { re: /xxpie\.com/i, make: createXxpie },
  { re: /pailixiang\.com/i, make: createPailixiang },
  { re: /alltuu\.com/i, make: createAlltuu },
];

function adapterFor(url) {
  for (const p of PLATFORMS) {
    if (p.re.test(url)) return p.make(url);
  }
  return null;
}

/* ------------------------------ 任务构建 ------------------------------ */
async function buildJob(url, opts) {
  const adapter = adapterFor(url);
  if (!adapter) throw new Error("暂不支持这个平台的链接（支持 PhotoPlus / 享像派 / 拍立享 / 喔图）");
  await adapter.load();
  currentAdapter = adapter;

  const mode = opts.group === "auto" ? (adapter.preferAlbum ? "album" : "date") : opts.group;
  const root = safeName(opts.name || adapter.title || "照片直播", 70);
  const seen = new Set();
  const used = new Set();
  const items = [];

  for (const g of adapter.groups) {
    const photos = await adapter.fetchGroup(g, opts.limit || 0);
    for (const p of photos) {
      if (seen.has(p.uid)) continue;
      seen.add(p.uid);
      let l2 = "";
      if (mode === "album" && p.group) l2 = safeName(normalizeAlbum(p.group, p.date), 40);
      else if (mode !== "none") l2 = safeName(p.date || "未知日期", 40);
      const folder = l2 ? `${root}/${l2}` : root;
      const stem = p.name.replace(/\.[^.]+$/, "");
      const ext = p.name.slice(stem.length) || ".jpg";
      let name = p.name;
      let n = 1;
      while (used.has((folder + "/" + name).toLowerCase())) {
        n += 1;
        name = `${stem} (${n})${ext}`;
      }
      used.add((folder + "/" + name).toLowerCase());
      items.push({ u: p.url, p: `${folder}/${name}`, s: p.size || 0, id: p.uid });
    }
  }

  return {
    url, platform: adapter.platform, title: root, mode,
    groups: adapter.groups.map(g => ({ name: g.name, count: g.count })),
    total: items.length,
    totalBytes: items.reduce((a, b) => a + (b.s || 0), 0),
    items,
    createdAt: Date.now(),
  };
}

/* ------------------------------ 下载执行 ------------------------------ */
function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function waitDownload(id) {
  let ticks = 0;
  while (ticks < 2400) {
    await sleep(600);
    ticks++;
    let arr = [];
    try { arr = await chrome.downloads.search({ id }); } catch (e) { return { ok: false, err: String(e) }; }
    const d = arr && arr[0];
    if (!d) return { ok: false, err: "notfound" };
    if (d.state === "complete") return { ok: true, bytes: d.fileSize || d.bytesReceived || 0 };
    if (d.state === "interrupted") return { ok: false, err: d.error || "interrupted" };
  }
  return { ok: false, err: "timeout" };
}

async function getProg() {
  const o = await chrome.storage.local.get(PROG_KEY);
  return o[PROG_KEY] || null;
}

async function setProg(p) {
  await chrome.storage.local.set({ [PROG_KEY]: p });
}

async function broadcast(msg) {
  try { chrome.runtime.sendMessage(msg).catch(() => {}); } catch (e) { /* popup 没开 */ }
  const p = await getProg();
  if (p && p.tabId) {
    try { chrome.tabs.sendMessage(p.tabId, msg).catch(() => {}); } catch (e) {}
  }
}

async function runJob() {
  if (running) return;
  running = true;
  try {
    const { [JOB_KEY]: job } = await chrome.storage.local.get(JOB_KEY);
    let prog = await getProg();
    if (!job || !prog || prog.state !== "running") return;

    let cursor = prog.cursor || 0;
    let ok = prog.ok || 0, fail = prog.fail || 0, bytes = prog.bytes || 0;
    const total = job.items.length;
    let lastSave = 0;
    let stopped = false;
    let lastRefresh = Date.now();

    const save = async (state) => {
      const p = {
        state: state || "running", total, cursor, ok, fail, bytes,
        title: job.title, platform: job.platform, tabId: prog.tabId,
        startedAt: prog.startedAt || Date.now(), mode: job.mode,
      };
      await setProg(p);
      broadcast({ type: "progress", ...p });
      return p;
    };

    // 图片链接带时效签名，任务跑久了会过期：定时重新拉一遍列表换新链接
    const refreshUrls = async () => {
      try {
        let ad = currentAdapter;
        if (!ad) {
          ad = adapterFor(job.url);
          if (!ad) return 0;
          await ad.load();
          currentAdapter = ad;
        }
        const map = await ad.refresh();
        if (!map || !map.size) return 0;
        let n = 0;
        for (let i = cursor; i < job.items.length; i++) {
          const it = job.items[i];
          const nu = map.get(it.id);
          if (nu && nu !== it.u) { it.u = nu; n++; }
        }
        if (n) await chrome.storage.local.set({ [JOB_KEY]: job });
        return n;
      } catch (e) {
        return 0;
      }
    };

    const workers = [];
    for (let w = 0; w < CONCURRENCY; w++) {
      workers.push((async () => {
        for (;;) {
          if (stopped) return;
          if (cursor >= total) return;
          if (Date.now() - lastRefresh > 20 * 60 * 1000) {
            lastRefresh = Date.now();
            await refreshUrls();
          }
          const idx = cursor++;
          const it = job.items[idx];
          let r;
          try {
            const id = await chrome.downloads.download({
              url: it.u, filename: it.p, conflictAction: "uniquify", saveAs: false,
            });
            r = await waitDownload(id);
          } catch (e) {
            r = { ok: false, err: String(e) };
          }
          if (r.ok) { ok++; bytes += it.s || 0; } else { fail++; }
          const done = ok + fail;
          if (done - lastSave >= 5 || done === total) {
            lastSave = done;
            const p = await save("running");
            if (p.state !== "running") { stopped = true; return; }
          }
        }
      })());
    }

    await Promise.all(workers);

    // 失败偏多：刷新链接后，让用户再点一次继续即可补下（已下好的不会重复）
    if (fail > 0 && fail / Math.max(1, ok + fail) > 0.05 && cursor < total) {
      await refreshUrls();
    }

    const p2 = await getProg();
    if (p2 && p2.state === "running") {
      await save(cursor >= total ? "done" : "stopped");
    }
  } finally {
    running = false;
  }
}

/* ------------------------------ 消息处理 ------------------------------ */
async function handleDetect(url) {
  const adapter = adapterFor(url);
  if (!adapter) return { ok: false, error: "暂不支持这个平台的链接（支持 PhotoPlus / 享像派 / 拍立享 / 喔图）" };
  await adapter.load();
  return {
    ok: true, platform: adapter.platform, title: adapter.title, total: adapter.total,
    groups: adapter.groups.map(g => ({ name: g.name || "(全部)", count: g.count })),
    preferAlbum: adapter.preferAlbum,
  };
}

async function handleStart(url, opts, tabId) {
  const cur = await getProg();
  if (cur && cur.state === "running") {
    return { ok: false, error: "已经有任务在下载中，先暂停或等它结束" };
  }
  const job = await buildJob(url, opts);
  const prog = {
    state: "running", total: job.total, cursor: 0, ok: 0, fail: 0, bytes: 0,
    title: job.title, platform: job.platform, tabId: tabId || null,
    startedAt: Date.now(), mode: job.mode, totalBytes: job.totalBytes,
  };
  // 记录 path -> uid，便于刷新过期链接
  job.uidMap = null;
  await chrome.storage.local.set({ [JOB_KEY]: job, [PROG_KEY]: prog });
  broadcast({ type: "progress", ...prog });
  runJob();
  return { ok: true, total: job.total, title: job.title, totalBytes: job.totalBytes };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      if (msg.type === "detect") {
        sendResponse(await handleDetect(msg.url));
      } else if (msg.type === "start") {
        const tabId = (sender && sender.tab && sender.tab.id) || msg.tabId || null;
        sendResponse(await handleStart(msg.url, msg.opts || {}, tabId));
      } else if (msg.type === "stop") {
        const p = await getProg();
        if (p) { p.state = "paused"; await setProg(p); broadcast({ type: "progress", ...p }); }
        sendResponse({ ok: true });
      } else if (msg.type === "status") {
        const o = await chrome.storage.local.get([JOB_KEY, PROG_KEY]);
        sendResponse({ ok: true, progress: o[PROG_KEY] || null, job: o[JOB_KEY] ? { title: o[JOB_KEY].title, total: o[JOB_KEY].total } : null });
      } else if (msg.type === "resume") {
        const p = await getProg();
        if (p && (p.state === "paused" || p.state === "stopped")) {
          p.state = "running";
          await setProg(p);
          runJob();
        }
        sendResponse({ ok: true });
      } else {
        sendResponse({ ok: false, error: "unknown message" });
      }
    } catch (e) {
      sendResponse({ ok: false, error: String(e && e.message ? e.message : e) });
    }
  })();
  return true;   // 异步响应
});

/* 心跳：Service Worker 被回收后，靠闹钟把没跑完的任务接上 */
chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener(async (a) => {
  if (a.name !== ALARM_NAME) return;
  const p = await getProg();
  if (p && p.state === "running") runJob();
});

chrome.runtime.onStartup.addListener(async () => {
  const p = await getProg();
  if (p && p.state === "running") runJob();
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.storage.local.get(PROG_KEY).then(o => {
    const p = o[PROG_KEY];
    if (p && p.state === "running") runJob();
  });
});
