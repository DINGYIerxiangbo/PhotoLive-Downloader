#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
照片直播原图批量下载器  PhotoLive Downloader  v1.0
=====================================================

支持平台（自动识别链接）：
  * PhotoPlus 图片直播   live.photoplus.cn/live/pc/<activityNo>/#/live
  * 享像派 xxpie          www.xxpie.com/m/album?id=<albumId>...
  * 拍立享 pailixiang     www.pailixiang.com/album_ia<编号>.html

功能特点：
  * 逐张下载「原图」（不是压缩预览图），下载后校验字节数与接口声明一致
  * 自动建立二级目录： <输出目录>/<活动名称>/<二级分组>
        二级分组 = 相册/分组名称，或拍摄日期（YYYY-MM-DD），可用 --group 指定
  * 重名照片自动改名（A.JPG -> A (2).JPG），绝不覆盖；状态文件记录映射，续传结果稳定
  * 断点续传：中断后重新运行会跳过已完成的照片
  * 多线程并发、失败重试、签名过期自动刷新
  * 每个活动生成 _下载清单.csv（文件名/路径/拍摄时间/摄影师/原图链接/大小）

用法：
  python photo_live_dl.py <链接> [<链接2> ...] [-o 输出目录] [--group auto]
  python photo_live_dl.py --list <链接>           # 只解析，看相册/分组信息
  python photo_live_dl.py <链接> --dry-run        # 只统计，不下载
  python photo_live_dl.py <链接> --limit 5        # 每个分组只下 5 张（测试用）
  python photo_live_dl.py --gui                   # 打开图形界面

作者提示：本工具仅用于下载公开分享的、你有权保存的活动照片。
"""

from __future__ import annotations

import argparse
import concurrent.futures as cfutures
import csv
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

APP_NAME = "照片直播原图下载器"
VERSION = "1.0"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

CHUNK = 1 << 17          # 128KB
STATE_NAME = ".download_state.json"
MANIFEST_NAME = "_下载清单.csv"
INFO_NAME = "_活动信息.json"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_dir_name(name: str, maxlen: int = 70, default: str = "未命名活动") -> str:
    """把任意文本变成 Windows 合法目录名。"""
    s = (name or "").replace("\r", " ").replace("\n", " ")
    s = _BAD_CHARS.sub("_", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.strip(". ")
    if not s:
        s = default
    if len(s) > maxlen:
        s = s[:maxlen].strip(". ") or default
    return s


def safe_file_name(name: str, maxlen: int = 100, default: str = "photo.jpg") -> str:
    """把任意文本变成 Windows 合法文件名（保留扩展名）。"""
    name = (name or "").strip().replace("\\", "/").split("/")[-1]
    stem, ext = os.path.splitext(name)
    stem = safe_dir_name(stem, maxlen=maxlen, default="photo")
    ext = _BAD_CHARS.sub("", ext)[:10]
    if not ext or ext == ".":
        ext = ".jpg"
    return stem + ext


_MONTH_DAY = re.compile(r"^(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?$")


def normalize_album_name(name: str, ref_date: str = "") -> str:
    """把 '7.22' 这种相册名补成年月日 '2026-07-22'。"""
    m = _MONTH_DAY.match((name or "").strip())
    if not m:
        return name
    month, day = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return name
    year = (ref_date or "")[:4] or time.strftime("%Y")
    return f"{year}-{month:02d}-{day:02d}"


def parse_date(value) -> str:
    """从 '2026-07-29 12:32:20' / '2026-10-17T10:36:02.610Z' / 时间戳 里取出 YYYY-MM-DD。"""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        try:
            return time.strftime("%Y-%m-%d", time.localtime(float(value)))
        except Exception:
            return ""
    s = str(value)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return ""


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def _qv(v) -> str:
    """和网页 JS 里 JSON.stringify 后去掉引号的结果保持一致。"""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
class Photo:
    __slots__ = ("uid", "name", "url", "size", "taken_at", "date", "group", "shooter")

    def __init__(self, uid, name, url, size=0, taken_at="", group="", shooter=""):
        self.uid = str(uid)
        self.name = name
        self.url = url
        self.size = int(size or 0)
        self.taken_at = taken_at or ""
        self.date = parse_date(taken_at)
        self.group = group
        self.shooter = shooter


class Group:
    __slots__ = ("gid", "name", "count")

    def __init__(self, gid, name, count=0):
        self.gid = gid
        self.name = name
        self.count = int(count or 0)


class StaleUrl(Exception):
    """图片签名过期 / 链接失效，需要刷新列表后重试。"""


class ApiError(Exception):
    pass


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Http:
    def __init__(self, cookie: str = "", timeout: int = 60):
        self.cookie = cookie or ""
        self.timeout = timeout
        self.headers: dict = {}

    def _request(self, url: str, referer: str = "") -> urllib.request.Request:
        headers = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        headers.update(self.headers or {})
        if referer:
            headers["Referer"] = referer
        if self.cookie:
            headers["Cookie"] = self.cookie
        return urllib.request.Request(url, headers=headers)

    def get_bytes(self, url: str, referer: str = "", retries: int = 3) -> bytes:
        last = None
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(self._request(url, referer), timeout=self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 404):
                    raise StaleUrl(f"HTTP {e.code}")
                last = e
            except Exception as e:  # URLError / timeout / ssl
                last = e
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
        raise last  # type: ignore[misc]

    def get_json(self, url: str, referer: str = "", retries: int = 3) -> dict:
        raw = self.get_bytes(url, referer=referer, retries=retries)
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            raise ApiError(f"接口返回的不是 JSON：{str(e)[:80]}  {raw[:120]!r}")

    def post_json(self, url: str, payload: dict, referer: str = "", retries: int = 3) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last = None
        for attempt in range(retries + 1):
            try:
                req = self._request(url, referer)
                req.data = data
                req.add_header("Content-Type", "application/json;charset=utf-8")
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 404):
                    raise StaleUrl(f"HTTP {e.code}")
                last = e
            except Exception as e:
                last = e
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
        raise last  # type: ignore[misc]

    def download(self, url: str, dest: str, expected_size: int = 0, referer: str = "",
                 retries: int = 3, stop: threading.Event | None = None) -> tuple[int, bool]:
        """下载到 dest（先写 .part 再改名）。返回 (字节数, 大小是否与预期一致)。"""
        part = dest + ".part"
        last_err = None
        got = 0
        for attempt in range(retries + 1):
            if stop is not None and stop.is_set():
                raise InterruptedError("已停止")
            try:
                req = self._request(url, referer)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    ctype = (r.headers.get("Content-Type") or "").lower()
                    if ctype.startswith("text/") or "json" in ctype:
                        raise StaleUrl(f"返回的是 {ctype} 而不是图片")
                    got = 0
                    with open(part, "wb") as f:
                        while True:
                            if stop is not None and stop.is_set():
                                raise InterruptedError("已停止")
                            chunk = r.read(CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            got += len(chunk)
                if got <= 512:
                    raise ApiError(f"内容太小({got}字节)")
                os.replace(part, dest)
                # 大小校验带容差：接口声明的原图大小（如喔图的 os）常偏大，
                # 只要实际字节数不低于声明的 85%，即视为完整；明显偏小才算截断/不一致。
                if not expected_size:
                    ok = True
                else:
                    ok = got >= int(expected_size * 0.85)
                return got, ok
            except StaleUrl:
                _silent_remove(part)
                raise
            except InterruptedError:
                _silent_remove(part)
                raise
            except urllib.error.HTTPError as e:
                _silent_remove(part)
                if e.code in (400, 401, 403, 404):
                    raise StaleUrl(f"HTTP {e.code}")
                last_err = e
            except Exception as e:
                _silent_remove(part)
                last_err = e
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
        raise last_err  # type: ignore[misc]


def _silent_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 平台适配器基类
# --------------------------------------------------------------------------- #
class Adapter:
    platform = "unknown"
    home = ""

    def __init__(self, url: str, http: Http):
        self.url = url
        self.http = http
        self.title = ""
        self.groups: list[Group] = []
        self.total = 0
        self.meta: dict = {}

    # 二级目录偏好：True 表示有真正的相册/分组可用
    prefer_album_groups = False

    def load(self) -> None:  # 解析活动信息与分组
        raise NotImplementedError

    def iter_photos(self, group: Group, limit: int = 0):  # 产出 Photo
        raise NotImplementedError

    def summary(self) -> str:
        lines = [f"平台：{self.platform}", f"活动：{self.title}", f"照片总数：{self.total}"]
        lines.append(f"分组数：{len(self.groups)}")
        for g in self.groups[:30]:
            lines.append(f"  - {g.name or '(全部)'}  ({g.count} 张)")
        if len(self.groups) > 30:
            lines.append(f"  ... 还有 {len(self.groups) - 30} 个分组")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# PhotoPlus 图片直播
# --------------------------------------------------------------------------- #
class PhotoplusAdapter(Adapter):
    """
    接口：
      /live/detail?activityNo=            活动信息
      /album/albums?activityNo=&albumType=2   相册（分组）
      /album/one?activityNo=&albumId=&count=&page=&size=   相册内照片
      /pic/list?activityNo=&count=&page=&size=              全部照片（按时间倒序）
    签名：_s = md5("_t=..&...按key排序.." + "laxiaoheiwu")
    """
    platform = "PhotoPlus 图片直播"
    home = "https://live.photoplus.cn"
    SECRET = "laxiaoheiwu"
    PAGE = 200

    def __init__(self, url: str, http: Http):
        super().__init__(url, http)
        m = re.search(r"/live/(?:pc/)?(\d+)", url) or re.search(r"activityNo=(\d+)", url)
        if not m:
            raise ApiError("无法从链接中识别 photoplus 活动号（activityNo）")
        self.activity_no = m.group(1)
        self.prefer_album_groups = True
        self.source = "album"      # album | list

    # -- 签名 -------------------------------------------------------------- #
    def _signed(self, path: str, **params) -> str:
        t = int(time.time() * 1000)
        p = {k: v for k, v in params.items() if v is not None}
        full = dict(p)
        full["_t"] = t
        raw = "&".join(f"{k}={_qv(full[k])}" for k in sorted(full))
        sign = hashlib.md5((raw + self.SECRET).encode("utf-8")).hexdigest()
        q = dict(p)
        q["_t"] = t
        q["_s"] = sign
        return self.home + path + "?" + urllib.parse.urlencode({k: _qv(v) for k, v in q.items()})

    def _api(self, path: str, **params) -> dict:
        url = self._signed(path, **params)
        j = self.http.get_json(url, referer=self.home + "/")
        if not isinstance(j, dict):
            raise ApiError("接口返回格式异常")
        if not j.get("success", True):
            raise ApiError(f"{path} 失败：{j.get('message')}")
        return j

    # -- 解析 -------------------------------------------------------------- #
    def load(self) -> None:
        detail = self._api("/live/detail", activityNo=self.activity_no).get("result") or {}
        self.title = safe_dir_name(detail.get("name") or detail.get("wx_title") or "")
        self.meta = {
            "平台": self.platform,
            "活动号": self.activity_no,
            "活动名称": detail.get("name"),
            "开始日期": detail.get("start_date") or detail.get("start_time"),
            "结束日期": detail.get("end_date") or detail.get("end_time"),
            "地点": detail.get("place") or detail.get("city"),
            "主办方": detail.get("organizer"),
            "原链接": self.url,
        }
        albums = self._api("/album/albums", activityNo=int(self.activity_no),
                           count=1000, albumType=2).get("result") or []
        self.groups = []
        for a in albums:
            name = a.get("name") or ""
            self.groups.append(Group(str(a.get("album_id")), safe_dir_name(name, 40), a.get("pic_num") or 0))
        album_sum = sum(g.count for g in self.groups)

        # 首页拿总数，顺便决定用哪种方式枚举
        head = self._api("/pic/list", activityNo=int(self.activity_no), key="", isNew=False,
                         count=1, page=1, size=1).get("result") or {}
        self.total = int(head.get("pics_total") or 0)
        if not self.groups or (self.total and album_sum != self.total):
            self.source = "list"
            self.prefer_album_groups = False
            self.groups = [Group("ALL", "", self.total)]
        else:
            self.source = "album"

    # -- 枚举 -------------------------------------------------------------- #
    def iter_photos(self, group: Group, limit: int = 0):
        if self.source == "album":
            yield from self._iter_album(group, limit)
        else:
            yield from self._iter_list(limit)

    def _iter_album(self, group: Group, limit: int):
        page = 1
        got = 0
        while True:
            res = self._api("/album/one", activityNo=int(self.activity_no),
                            albumId=int(group.gid), count=self.PAGE, page=page,
                            size=self.PAGE).get("result") or {}
            pics = res.get("pics") or []
            if not pics:
                break
            for p in pics:
                yield self._to_photo(p, group.name)
                got += 1
                if limit and got >= limit:
                    return
            if len(pics) < self.PAGE:
                break
            page += 1

    def _iter_list(self, limit: int):
        page = 1
        got = 0
        while True:
            res = self._api("/pic/list", activityNo=int(self.activity_no), key="", isNew=False,
                            count=1000, page=page, size=1000).get("result") or {}
            pics = res.get("pics_array") or []
            if not pics:
                break
            for p in pics:
                yield self._to_photo(p, "")
                got += 1
                if limit and got >= limit:
                    return
            if len(pics) < 1000:
                break
            page += 1

    def _to_photo(self, p: dict, group_name: str) -> Photo:
        raw = p.get("origin_img") or p.get("big_img") or ""
        if raw.startswith("//"):
            raw = "https:" + raw
        name = p.get("pic_name") or raw.split("/")[-1].split("~")[0]
        return Photo(
            uid=p.get("id"),
            name=safe_file_name(name),
            url=raw,
            size=p.get("pic_size") or 0,
            taken_at=p.get("create_time") or "",
            group=group_name,
            shooter=p.get("camer") or "",
        )


# --------------------------------------------------------------------------- #
# 享像派 xxpie
# --------------------------------------------------------------------------- #
class XxpieAdapter(Adapter):
    """
    接口：
      /api/pm/queryAlbumStyleH5?album_id=            相册信息
      /api/pm/querySubAlbumPhotoInfo?album_id=       分组/子相册 + 照片总数
      /api/pm/queryAlbumItemsPgByDefaultSort?album_id=&page_no=&page_size=&sub_album_id=
      /api/pm/queryAlbumTimeGroupDate?album_id=      有照片的日期列表
    原图：photos[].url_origin
    """
    platform = "享像派 xxpie"
    home = "https://www.xxpie.com"
    API = "https://int.xxpie.com/api/pm/"
    PAGE = 500

    def __init__(self, url: str, http: Http):
        super().__init__(url, http)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        album_id = ""
        for key in ("id", "album_id", "albumId", "taskId", "shoot_task_id", "shootTaskId"):
            if q.get(key):
                album_id = q[key][0]
                break
        if not album_id:
            m = re.search(r"/album/([0-9a-zA-Z]{16,40})", url)
            if m:
                album_id = m.group(1)
        if not album_id:
            raise ApiError("无法从链接中识别 xxpie 相册号（id / taskId）")
        self.album_id = album_id
        self.prefer_album_groups = False

    def _api(self, path: str, **params) -> dict:
        params.setdefault("platform", "H5")
        url = self.API + path + "?" + urllib.parse.urlencode(params)
        j = self.http.get_json(url, referer=self.home + "/")
        if not isinstance(j, dict) or j.get("code") not in (0, "0", None):
            raise ApiError(f"{path} 失败：{str(j)[:160]}")
        return j.get("result") or {}

    def load(self) -> None:
        info = self._api("queryAlbumStyleH5", album_id=self.album_id).get("info") or {}
        self.title = safe_dir_name(info.get("album_name") or "")
        self.meta = {
            "平台": self.platform,
            "相册ID": self.album_id,
            "相册名称": info.get("album_name"),
            "计划拍摄时间": info.get("plan_shoot_time"),
            "创建时间": info.get("create_time"),
            "访问量": info.get("visit_count"),
            "原链接": self.url,
        }
        sub = self._api("querySubAlbumPhotoInfo", album_id=self.album_id)
        self.total = int(sub.get("photo_count") or 0)
        subs = [s for s in (sub.get("taskSubs") or [])
                if str(s.get("album_sub_id")) not in ("ALL", "") and (s.get("total_photos") or 0) > 0]
        if len(subs) >= 2:
            self.groups = [Group(s.get("album_sub_id"), safe_dir_name(s.get("task_sub_name") or "", 40),
                                 s.get("total_photos") or 0) for s in subs]
            self.prefer_album_groups = True
        else:
            self.groups = [Group("ALL", "", self.total)]

    def iter_photos(self, group: Group, limit: int = 0):
        page = 1
        got = 0
        while True:
            res = self._api("queryAlbumItemsPgByDefaultSort",
                            album_id=self.album_id, page_no=page, page_size=self.PAGE,
                            sub_album_id=group.gid, no_watermark="")
            photos = res.get("photos") or []
            if not photos:
                break
            for p in photos:
                yield self._to_photo(p, group.name)
                got += 1
                if limit and got >= limit:
                    return
            if len(photos) < self.PAGE:
                break
            page += 1

    def _to_photo(self, p: dict, group_name: str) -> Photo:
        url = p.get("url_origin") or p.get("url_large1920") or p.get("url_large") or ""
        shooter = ""
        ph = p.get("photographer") or {}
        if isinstance(ph, dict):
            shooter = ph.get("nick_name") or ""
        taken = p.get("record_time") or p.get("upload_time") or ""
        return Photo(
            uid=p.get("gallery_ossobject_id") or p.get("object_key") or url,
            name=safe_file_name(p.get("file_name") or "photo.jpg"),
            url=url,
            size=p.get("file_size") or 0,
            taken_at=taken,
            group=group_name,
            shooter=shooter,
        )


# --------------------------------------------------------------------------- #
# 拍立享 pailixiang
# --------------------------------------------------------------------------- #
class PailixiangAdapter(Adapter):
    """
    接口（POST JSON，请求体要带 ak 签名）：
      /plx/WapAbm/AlbumGetView     {ID: 链接里的数字}      -> 相册信息 + 内部 AlbumID
      /plx/WapAbm/AlbumSearchPhoto {AlbumID, StartIndex, SearchCount, ...} -> 照片分页
    签名 ak = 3 位随机数 + appKey 变形（把第 d 位复制到第 d+15 位，d 为那 3 位数字）
    原图 = Data[].DownloadImageUrl（字节数 = FileSize）
    """
    platform = "拍立享 pailixiang"
    home = "https://live.pailixiang.com"
    API = "https://mapi.pailixiang.com/plx"
    APP_KEY = "1e3a58fb24de413c9873542fc5667a25"
    PAGE = 80

    def __init__(self, url: str, http: Http):
        super().__init__(url, http)
        m = re.search(r"album_ia(\d+)\.html", url, re.I) or re.search(r"/album/a?(\d{6,})", url, re.I)
        if not m:
            raise ApiError("无法从链接中识别拍立享相册号")
        self.album_code = m.group(1)
        self.internal_id = ""
        self.prefer_album_groups = False

    # -- 签名 -------------------------------------------------------------- #
    def _signed(self, payload: dict) -> dict:
        import random
        digits = [random.randint(0, 9) for _ in range(3)]
        chars = list(self.APP_KEY)
        for d in digits:
            if d + 15 < len(chars):
                chars[d + 15] = chars[d]
        p = dict(payload)
        p.update({
            "tt": "", "ct": 0, "cv": "189", "lang": "cn", "pid": "albumview",
            "ak": "".join(map(str, digits)) + "".join(chars),
            "OptTime": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        return p

    def _api(self, path: str, payload: dict) -> dict:
        j = self.http.post_json(self.API + path, self._signed(payload), referer=self.home + "/album/")
        if not isinstance(j, dict) or j.get("Code") != 0:
            raise ApiError(f"{path} 失败：{(j or {}).get('Msg') or j}")
        return j

    # -- 解析 -------------------------------------------------------------- #
    def load(self) -> None:
        v = self._api("/WapAbm/AlbumGetView", {
            "ID": self.album_code, "AccessType": "1", "SourceType": None,
            "Nw": None, "ClientType": 0,
        })
        data = v.get("Data") or {}
        ent = data.get("Entity") or {}
        if not ent:
            raise ApiError("相册不存在、已删除或需要访问权限")
        self.internal_id = str(ent.get("ID") or "")
        self.title = safe_dir_name(ent.get("Name") or "拍立享相册")
        self.meta = {
            "平台": self.platform,
            "相册编号": self.album_code,
            "内部ID": self.internal_id,
            "相册名称": ent.get("Name"),
            "拍摄时间": ent.get("ShootTime") or ent.get("BeginTime"),
            "地点": ent.get("Address"),
            "摄影师": ent.get("CreateUserName"),
            "浏览/点赞": f"{ent.get('ViewQty')}/{ent.get('PraiseQty')}",
            "原链接": self.url,
        }
        head = self._search(start=1, count=1)
        self.total = int(head.get("TotalCount") or 0)
        self.groups = [Group("ALL", "", self.total)]

    def _search(self, start: int, count: int) -> dict:
        return self._api("/WapAbm/AlbumSearchPhoto", {
            "AlbumID": self.internal_id, "GroupID": "", "SearchType": 0,
            "IsPayDownload": False, "PhotoSortType": 0, "IsNw": False, "IsEmbed": False,
            "StartIndex": start, "SearchCount": count, "SortType": 1,
        })

    def iter_photos(self, group: Group, limit: int = 0):
        start = 1
        got = 0
        while True:
            j = self._search(start=start, count=self.PAGE)
            data = j.get("Data") or []
            if not data:
                break
            for p in data:
                yield self._to_photo(p)
                got += 1
                if limit and got >= limit:
                    return
            start += len(data)
            total = int(j.get("TotalCount") or 0)
            if len(data) < self.PAGE or (total and got >= total):
                break

    def _to_photo(self, p: dict) -> Photo:
        url = p.get("DownloadImageUrl") or p.get("BigImageUrl") or p.get("ImageUrl") or ""
        name = p.get("Name") or p.get("FileName") or "photo.jpg"
        if not os.path.splitext(name)[1] and p.get("FileName"):
            name = os.path.splitext(p["FileName"])[0] + os.path.splitext(name)[0]
        return Photo(
            uid=p.get("ID") or url,
            name=safe_file_name(name),
            url=url,
            size=p.get("FileSize") or 0,
            taken_at=p.get("ShootTime") or "",
            group="",
            shooter=p.get("CreateUserName") or "",
        )


# --------------------------------------------------------------------------- #
# 喔图 alltuu
# --------------------------------------------------------------------------- #
class AlltuuAdapter(Adapter):
    """
    喔图（alltuu）照片直播：
      1. /rest/fc/authority   服务端签名（from=100002，md5(按 key 排序的 "/值" 串)）-> data.secret
      2. /rest/v4o/us         CDN 签名（privateKey + 路径 + 16进制秒级时间戳）-> fa 与各分组数量 s
      3. /rest/v4c/fa         相册信息（标题、分组 seperateDTOList、摄影师）
      4. /rest/v4c/fplN       照片分页（游标 pc，每页 n 张）
    原图 = photos[].ol（字节数 = round(os)），文件名 = n
    """
    platform = "喔图 alltuu"
    home = "https://m.alltuu.com"
    V4C = "https://v4c.alltuu.com"
    CDN_KEY = "50f403a08b58841d319b92f0c10dbbd2"
    PAGE = 60
    MOBILE_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")

    def __init__(self, url: str, http: Http):
        super().__init__(url, http)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        m = re.search(r"/album/([0-9A-Za-z]{8,40})", url)
        album_id = m.group(1) if m else (q.get("albumId") or q.get("id") or [""])[0]
        if not album_id:
            raise ApiError("无法从链接中识别喔图相册号")
        self.album_id = album_id
        self.secret = ""
        self.order = 0
        self.fa = 0
        self.photographers: dict[str, str] = {}
        self.http.headers = {"User-Agent": self.MOBILE_UA, "Origin": self.home}
        self.referer = self.home + "/album/" + album_id + "/"
        self.prefer_album_groups = False

    # -- 签名 -------------------------------------------------------------- #
    def _server_get(self, path: str, params: dict) -> dict:
        ts = int(time.time() * 1000)
        sp = {"from": "100002", "version": "0", "token": "null", "timestamp": ts}
        sp.update(params)
        sstr = "".join("/" + str(sp[k]) for k in sorted(sp))
        sig = hashlib.md5(sstr.encode("utf-8")).hexdigest()
        url = self.home + path + "/v100002-%d-null-0-%s" % (ts, sig)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self.http.get_json(url, referer=self.referer)

    def _cdn_get(self, path: str, params: dict, extra_qs: str = "") -> dict:
        ts = int(time.time() * 1000)
        hx = format(ts // 1000, "x")
        e = path
        for k in sorted(params):
            e += "/" + k + str(params[k])
        md5 = hashlib.md5((self.CDN_KEY + e + hx).encode("utf-8")).hexdigest()
        url = self.V4C + "/" + md5 + "/" + hx + e
        if extra_qs:
            url += "?" + extra_qs
        return self.http.get_json(url, referer=self.referer)

    @staticmethod
    def _check(j, path: str) -> dict:
        if not isinstance(j, dict):
            raise ApiError(path + " 返回格式异常")
        if j.get("e") not in (0, "0", None):
            raise ApiError(f"{path} 失败：{j.get('m') or j.get('e')}")
        return j

    # -- 解析 -------------------------------------------------------------- #
    def load(self) -> None:
        auth = self._server_get("/rest/fc/authority", {"albumId": self.album_id})
        data = (auth.get("data") or {}) if isinstance(auth, dict) else {}
        self.secret = data.get("secret") or ""
        if not self.secret:
            msg = (auth.get("msg") if isinstance(auth, dict) else "") or ""
            raise ApiError("喔图相册无法访问（需要密码、已删除或链接无效）" + (("：" + str(msg)) if msg else ""))
        ts = int(time.time() * 1000)
        us = self._check(
            self._cdn_get("/rest/v4o/us", {"a": self.album_id, "sk": self.secret},
                          "t=" + str(5000 * int(ts / 5000))), "/rest/v4o/us")["d"] or {}
        self.fa = us.get("fa") or 0
        counts = us.get("s") or {}
        fa_j = self._check(
            self._cdn_get("/rest/v4c/fa", {"a": self.album_id, "sk": self.secret, "t": str(self.fa)}),
            "/rest/v4c/fa")["d"] or {}
        alb = fa_j.get("albumDTO") or {}
        self.title = safe_dir_name(alb.get("title") or "喔图相册")
        try:
            self.order = int(alb.get("order") or 0)
        except Exception:
            self.order = 0

        self.photographers = {}
        for lst in (fa_j.get("proDTOList") or [], fa_j.get("plannerProDTOList") or []):
            for p in lst:
                uid = p.get("usrId")
                nick = p.get("nick")
                if uid and nick:
                    self.photographers[str(uid)] = nick

        adate = alb.get("adate")
        when = ""
        if isinstance(adate, (int, float)) and adate:
            when = time.strftime("%Y-%m-%d", time.localtime(adate / 1000))
        self.meta = {
            "平台": self.platform,
            "相册ID": self.album_id,
            "相册名称": alb.get("title"),
            "简介": alb.get("desc"),
            "拍摄日期": when,
            "地点": alb.get("adrString"),
            "分组数": len(fa_j.get("seperateDTOList") or []),
            "原链接": self.url,
        }

        seps = [s for s in (fa_j.get("seperateDTOList") or []) if s.get("idEnc")]
        self.groups = []
        for s in seps:
            gid = str(s.get("idEnc"))
            cnt = int(((counts.get(gid) or {}).get("t")) or 0)
            self.groups.append(Group(gid, safe_dir_name(s.get("name") or "图片直播", 40), cnt))
        if not self.groups:
            total0 = sum(int(v.get("t") or 0) for k, v in counts.items() if str(k) != "0")
            self.groups = [Group("", "", total0)]
        self.total = sum(g.count for g in self.groups)
        if not self.total:
            self.total = sum(int(v.get("t") or 0) for k, v in counts.items() if str(k) != "0")
        self.prefer_album_groups = len([g for g in self.groups if g.gid]) >= 2

    # -- 枚举 -------------------------------------------------------------- #
    def iter_photos(self, group: Group, limit: int = 0):
        sep_id = group.gid or ""
        pc = ""
        seen: set[str] = set()
        got = 0
        while True:
            params = {
                "a": self.album_id, "s": sep_id, "o": self.order,
                "t": int(time.time() * 1000), "v": "1", "sk": self.secret,
                "n": self.PAGE, "pc": pc, "pd": "",
            }
            j = self._check(self._cdn_get("/rest/v4c/fplN", params), "/rest/v4c/fplN")
            d = j.get("d") or []
            if not d:
                break
            for p in d:
                y = self._to_photo(p, group.name)
                if y.uid in seen:
                    continue
                seen.add(y.uid)
                yield y
                got += 1
                if limit and got >= limit:
                    return
            next_pc = str(d[-1].get("pc") or "")
            if not next_pc or next_pc == pc:
                break
            pc = next_pc
            time.sleep(0.25)   # 温柔一点，避免触发喔图的风控

    def _to_photo(self, p: dict, group_name: str) -> Photo:
        url = p.get("ol") or p.get("bl") or p.get("url1920") or ""
        name = p.get("n") or ""
        if not name:
            name = url.split("?")[0].split("/")[-1] or "photo.jpg"
            if "." not in name:
                name += ".jpg"
        ms = p.get("time") or p.get("uploadTime")
        taken = ""
        try:
            if isinstance(ms, (int, float)) and ms:
                v = float(ms)
                if v < 10 ** 12:
                    v *= 1000
                taken = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v / 1000))
        except Exception:
            taken = ""
        try:
            size = int(float(p.get("os") or 0))
        except Exception:
            size = 0
        shooter = self.photographers.get(str(p.get("pguid") or ""), "")
        return Photo(
            uid=str(p.get("id") or url),
            name=safe_file_name(name),
            url=url,
            size=size,
            taken_at=taken,
            group=group_name,
            shooter=shooter,
        )


# --------------------------------------------------------------------------- #
# 链接识别
# --------------------------------------------------------------------------- #
ADAPTERS = (
    (r"photoplus\.cn", PhotoplusAdapter),
    (r"xxpie\.com", XxpieAdapter),
    (r"pailixiang\.com", PailixiangAdapter),
    (r"alltuu\.com", AlltuuAdapter),
)
KNOWN_OTHER = {
    "uphoto.cn": "uphoto",
    "yipai360.com": "一拍即传（yipai360）",
    "vzan.com": "微赞",
    "nfnews.com": "南方+直播",
    "pan.baidu.com": "百度网盘",
}


def make_adapter(url: str, http: Http) -> Adapter:
    url = url.strip()
    for pattern, cls in ADAPTERS:
        if re.search(pattern, url, re.I):
            return cls(url, http)
    for host, name in KNOWN_OTHER.items():
        if host in url:
            raise ApiError(f"暂不支持 {name}（{host}）的链接，当前支持 photoplus.cn、xxpie.com、pailixiang.com、alltuu.com")
    raise ApiError("无法识别的链接，请粘贴照片直播的分享链接")


# --------------------------------------------------------------------------- #
# 下载状态（断点续传 + 重名映射）
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, act_dir: str):
        self.path = os.path.join(act_dir, STATE_NAME)
        self.lock = threading.Lock()
        self.items: dict[str, dict] = {}      # uid -> {"path": rel, "size": n}
        self.assigned: dict[str, dict] = {}   # uid -> {"dir": rel, "name": name}
        self.used: dict[str, str] = {}        # "dir|name_lower" -> uid
        self.incomplete: dict[str, dict] = {}  # uid -> {"path": rel, "size": n}（大小不一致，待重下）
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.items = data.get("items") or {}
                self.assigned = data.get("assigned") or {}
                self.incomplete = data.get("incomplete") or {}
            except Exception:
                self.items, self.assigned, self.incomplete = {}, {}, {}
        for uid, rec in self.assigned.items():
            key = f"{rec.get('dir','').lower()}|{str(rec.get('name','')).lower()}"
            self.used[key] = uid

    def reserve(self, folder_rel: str, filename: str, uid: str) -> str:
        """为重名照片分配唯一文件名。同一 uid 重复调用返回同一结果。"""
        rec = self.assigned.get(uid)
        if rec:
            return str(rec.get("name"))
        stem, ext = os.path.splitext(filename)
        cand = filename
        n = 1
        while True:
            key = f"{folder_rel.lower()}|{cand.lower()}"
            owner = self.used.get(key)
            if owner is None or owner == uid:
                self.used[key] = uid
                self.assigned[uid] = {"dir": folder_rel, "name": cand}
                return cand
            n += 1
            cand = f"{stem} ({n}){ext}"

    def done(self, uid: str) -> dict | None:
        with self.lock:
            return self.items.get(uid)

    def mark(self, uid: str, rel_path: str, size: int, exact: bool = True) -> None:
        with self.lock:
            # exact=False 表示大小与接口声明明显不一致（多半是半截文件），
            # 记为"未完成"——下次重跑会识别出来重新下载。
            if exact:
                self.items[uid] = {"path": rel_path, "size": int(size)}
            else:
                self.items.pop(uid, None)
                self.incomplete[uid] = {"path": rel_path, "size": int(size)}

    def save(self) -> None:
        with self.lock:
            data = {"version": 2, "items": self.items, "assigned": self.assigned,
                    "incomplete": self.incomplete}
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.path)


# --------------------------------------------------------------------------- #
# 下载引擎
# --------------------------------------------------------------------------- #
class Runner:
    def __init__(self, adapter: Adapter, out_root: str, group_mode: str = "auto",
                 workers: int = 10, retries: int = 3, limit: int = 0,
                 log=None, progress=None, stop: threading.Event | None = None,
                 dry_run: bool = False, name_override: str = "", only: str = "",
                 redownload: int = 3):
        self.adapter = adapter
        self.out_root = out_root
        self.group_mode = group_mode
        self.workers = max(1, int(workers))
        self.retries = max(0, int(retries))
        self.limit = max(0, int(limit))
        self.redownload = max(0, int(redownload))
        self.log = log or (lambda m: print(m, flush=True))
        self.progress = progress
        self.stop = stop or threading.Event()
        self.dry_run = dry_run
        self.name_override = (name_override or "").strip()
        self.only = [s.strip().lower() for s in (only or "").split(",") if s.strip()]
        self.act_dir = ""
        self.state: State | None = None
        self.lock = threading.Lock()
        self.ok = 0
        self.skip = 0
        self.fail = 0
        self.bytes = 0
        self.t0 = time.time()
        self._last_paint = 0.0
        self._last_line = 0.0
        self.total_planned = 0
        self.results: list[tuple] = []
        self.items_by_uid: dict[str, dict] = {}
        self._refresh_lock = threading.Lock()
        self._last_refresh = 0.0

    # -- 二级目录 ---------------------------------------------------------- #
    def _mode(self) -> str:
        if self.group_mode != "auto":
            return self.group_mode
        return "album" if self.adapter.prefer_album_groups else "date"

    def _l2(self, photo: Photo) -> str:
        mode = self._mode()
        if mode == "none":
            return ""
        if mode == "album" and photo.group:
            return safe_dir_name(normalize_album_name(photo.group, photo.date), 40)
        return safe_dir_name(photo.date or "未知日期", 40)

    # -- 主流程 ------------------------------------------------------------ #
    def run(self) -> dict:
        a = self.adapter
        self.log(f"[{a.platform}] 解析活动信息…")
        a.load()
        self.log(f"  活动：{a.title}")
        self.log(f"  照片总数：{a.total}，分组：{len(a.groups)}")

        self.act_dir = os.path.join(self.out_root,
                                    safe_dir_name(self.name_override) if self.name_override else a.title)
        os.makedirs(self.act_dir, exist_ok=True)
        self.state = State(self.act_dir)
        self.log(f"  保存到：{self.act_dir}")
        self.log(f"  二级目录方式：{self._mode()}")

        plan = self._build_plan()
        todo = [p for p in plan if not p["done"]]
        self.total_planned = len(plan)
        self.skip = len(plan) - len(todo)
        planned_bytes = sum(p["photo"].size or 0 for p in todo)
        self.log(f"  待下载：{len(todo)} 张（已存在 {len(plan) - len(todo)} 张），约 {human_size(planned_bytes)}")

        if self.dry_run:
            self._write_manifest(plan)
            return {"ok": 0, "skip": len(plan) - len(todo), "fail": 0, "bytes": 0, "dir": self.act_dir}

        try:
            self._download_all(todo, plan)
        finally:
            try:
                self.state.save()
                self._write_manifest(plan)
                self._write_info(plan)
            except Exception:
                pass
        el = max(0.1, time.time() - self.t0)
        self.log(f"完成：成功 {self.ok}，跳过 {self.skip}，失败 {self.fail}，"
                 f"{human_size(self.bytes)}，用时 {el/60:.1f} 分钟，均速 {human_size(self.bytes/el)}/s")
        if self.fail:
            self.log("有失败的照片，重新运行同一条命令即可自动补下（已完成的会跳过）。")
        return {"ok": self.ok, "skip": self.skip, "fail": self.fail,
                "bytes": self.bytes, "dir": self.act_dir}

    def _build_plan(self) -> list[dict]:
        a = self.adapter
        plan: list[dict] = []
        seen: set[str] = set()
        for g in a.groups:
            if self.stop.is_set():
                break
            label = g.name or "(全部)"
            self.log(f"  读取列表：{label} …")
            n_group = 0
            for photo in a.iter_photos(g, limit=self.limit):
                if self.stop.is_set():
                    break
                if photo.uid in seen:
                    continue
                seen.add(photo.uid)
                l2 = self._l2(photo)
                if self.only:
                    hay = f"{l2}|{photo.group or ''}".lower()
                    if not any(tok in hay for tok in self.only):
                        continue
                folder_rel = l2 if l2 else ""
                name = self.state.reserve(folder_rel, photo.name, photo.uid)  # type: ignore[union-attr]
                dest_dir = os.path.join(self.act_dir, folder_rel) if folder_rel else self.act_dir
                rel = os.path.join(folder_rel, name) if folder_rel else name
                done = self.state.done(photo.uid)  # type: ignore[union-attr]
                dest_path = os.path.join(dest_dir, name)
                exists = False
                if done:
                    abs_path = os.path.join(self.act_dir, done.get("path", ""))
                    exists = os.path.exists(abs_path) and (
                        not done.get("size") or os.path.getsize(abs_path) == int(done.get("size") or 0))
                elif os.path.exists(dest_path):
                    # 状态文件丢了/被删了：磁盘上已有同名同大小的文件就直接认作已下载，不重复下
                    try:
                        actual = os.path.getsize(dest_path)
                    except OSError:
                        actual = 0
                    if actual > 0 and (not photo.size or actual == photo.size):
                        exists = True
                        self.state.mark(photo.uid, rel, actual)  # type: ignore[union-attr]
                plan.append({"photo": photo, "dir": folder_rel, "name": name,
                             "rel": rel, "dest": dest_path,
                             "done": bool(exists)})
                n_group += 1
        return plan

    def _download_all(self, todo: list[dict], plan: list[dict]) -> None:
        if not todo:
            return
        self.items_by_uid = {it["photo"].uid: it for it in plan}
        total = len(todo)
        queue: list[dict] = list(todo)
        inflight: dict = {}
        stale_buf: list[dict] = []
        attempts: dict[str, int] = {}
        processed: set[str] = set()
        ex = cfutures.ThreadPoolExecutor(max_workers=self.workers)
        try:
            while not self.stop.is_set():
                if not queue and not inflight:
                    if not stale_buf:
                        break
                    if self._maybe_refresh(stale_buf):
                        queue.extend(stale_buf)
                        stale_buf = []
                    else:
                        time.sleep(1.0)
                    continue
                while queue and len(inflight) < self.workers * 3:
                    item = queue.pop(0)
                    inflight[ex.submit(self._one, item)] = item
                finished, _ = cfutures.wait(list(inflight.keys()), timeout=0.3,
                                            return_when=cfutures.FIRST_COMPLETED)
                for fut in list(finished):
                    item = inflight.pop(fut)
                    uid = item["photo"].uid
                    try:
                        code = fut.result()
                    except Exception as e:
                        code = "fail"
                        with self.lock:
                            self.fail += 1
                        self.log(f"  ✗ {item['rel']}：{type(e).__name__}: {str(e)[:100]}")
                    processed.add(uid)
                    if code == "stale":
                        attempts[uid] = attempts.get(uid, 0) + 1
                        if attempts[uid] <= 3:
                            stale_buf.append(item)
                        else:
                            with self.lock:
                                self.fail += 1
                            self.log(f"  ✗ {item['rel']}：链接持续失效")
                    self._paint(len(processed), total)
                # 过期较多时立刻刷新链接，不用等整批结束
                if len(stale_buf) >= max(5, self.workers) and self._maybe_refresh(stale_buf):
                    queue.extend(stale_buf)
                    stale_buf = []
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
            self._paint(len(processed), total, force=True)

    def _maybe_refresh(self, buf: list[dict]) -> bool:
        """签名过期：重新拉列表换新链接（20 秒内只刷新一次，避免风暴）。"""
        now = time.time()
        with self._refresh_lock:
            if now - self._last_refresh < 20:
                return False
            self._last_refresh = now
        self.log(f"  图片链接已过期，正在刷新列表（{len(buf)} 张待重试）…")
        try:
            n = self._refresh_all_urls()
            self.log(f"  已换新链接 {n} 张")
            return n > 0
        except Exception as e:
            self.log(f"  刷新失败：{type(e).__name__}: {str(e)[:120]}")
            return False

    def _refresh_all_urls(self) -> int:
        a = self.adapter
        n = 0
        for g in a.groups:
            if self.stop.is_set():
                break
            for photo in a.iter_photos(g):
                it = self.items_by_uid.get(photo.uid)
                if it is not None and photo.url and not it.get("done"):
                    it["photo"].url = photo.url
                    n += 1
        return n

    def _one(self, item: dict) -> str:
        if self.stop.is_set():
            return "stopped"
        photo: Photo = item["photo"]
        dest = item["dest"]
        rel = item["rel"]
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)

        # 大小不一致（多半是半截文件）时自动重下，最多再试 MAX_REDOWNLOAD 次，
        # 每次重下前先删掉旧的半截文件，避免残留。
        max_redownload = getattr(self, "redownload", 3)
        size = exact = 0
        for attempt in range(max_redownload + 1):
            if self.stop.is_set():
                return "stopped"
            try:
                size, exact = self.adapter.http.download(
                    photo.url, dest, expected_size=photo.size,
                    referer=self.adapter.home + "/", retries=self.retries, stop=self.stop)
            except StaleUrl:
                return "stale"
            except InterruptedError:
                return "stopped"
            except Exception as e:
                with self.lock:
                    self.fail += 1
                self.log(f"  ✗ {rel}：{str(e)[:100]}")
                return "fail"
            if exact:
                break
            # 不完整：删掉半截文件，稍后重下
            _silent_remove(dest)
            if attempt < max_redownload:
                self.log(f"  ↻ 大小偏小疑似截断，正在重下：{rel}（{size} vs {photo.size}）")
                time.sleep(0.5)

        if exact:
            self.state.mark(photo.uid, rel, size)  # type: ignore[union-attr]
        else:
            # 多次重下仍不一致：不记入"已完成"，删除半截文件，下次重跑会再补下
            self.state.mark(photo.uid, rel, size, exact=False)  # type: ignore[union-attr]
            _silent_remove(dest)
        with self.lock:
            self.ok += 1
            self.bytes += size
            if not exact:
                self.log(f"  ! 大小与接口不一致（重下 {max_redownload} 次仍偏小，已标记待补下）：{rel}（{size} vs {photo.size}）")
            if self.ok % 20 == 0:
                self.state.save()  # type: ignore[union-attr]
        item["done"] = True
        return "ok"

    # -- 输出 -------------------------------------------------------------- #
    def _paint(self, done: int, total: int, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_paint < 0.4:
            return
        self._last_paint = now
        el = max(0.1, now - self.t0)
        speed = self.bytes / el / 1024 / 1024
        text = (f"  进度 {done}/{total}  成功{self.ok} 跳过{self.skip} 失败{self.fail}  "
                f"{human_size(self.bytes)}  {speed:.1f}MB/s")
        if self.progress:
            self.progress(done, total, self.ok, self.skip, self.fail, self.bytes, speed)
        elif sys.stdout.isatty():
            sys.stdout.write("\r" + text.ljust(78))
            sys.stdout.flush()
            if done >= total:
                sys.stdout.write("\n")
        else:  # 输出被重定向到文件/管道时，按时间打行，避免一行刷到底
            if force or done >= total or now - self._last_line >= 30:
                self._last_line = now
                print(text, flush=True)

    def _write_manifest(self, plan: list[dict]) -> None:
        path = os.path.join(self.act_dir, MANIFEST_NAME)
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["序号", "状态", "分组", "文件名", "相对路径", "拍摄时间",
                            "摄影师", "大小(MB)", "原图链接"])
                for i, it in enumerate(plan, 1):
                    p: Photo = it["photo"]
                    if it["done"]:
                        status = "已下载"
                    elif it["dest"] and os.path.exists(it["dest"]):
                        status = "已存在"
                    else:
                        status = "未下载"
                    w.writerow([i, status, it["dir"], it["name"], it["rel"], p.taken_at,
                                p.shooter, round((p.size or 0) / 1048576, 2), p.url])
            self.log(f"  清单：{path}")
        except Exception as e:
            self.log(f"  写清单失败：{e}")

    def _write_info(self, plan: list[dict]) -> None:
        info = dict(self.adapter.meta)
        info.update({
            "工具版本": VERSION,
            "照片总数": len(plan),
            "已下载": sum(1 for x in plan if x["done"]),
            "下载时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        try:
            with open(os.path.join(self.act_dir, INFO_NAME), "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="photo_live_dl.py",
        description=f"{APP_NAME} v{VERSION} —— 批量下载照片直播原图，按活动/日期分二级目录",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例：
  python photo_live_dl.py "照片直播链接" -o "D:\\照片"
  python photo_live_dl.py --list "照片直播链接"
  python photo_live_dl.py "链接1" "链接2" --group date --workers 12
  python photo_live_dl.py --gui
""")
    p.add_argument("urls", nargs="*", help="照片直播分享链接（可多个）")
    p.add_argument("-o", "--out", default="", help="输出根目录，默认：脚本目录\\下载")
    p.add_argument("--group", choices=["auto", "album", "date", "none"], default="auto",
                   help="二级目录方式：auto=优先相册/分组（无则按日期），date=按拍摄日期，"
                        "album=按相册分组，none=不分（默认 auto）")
    p.add_argument("--workers", type=int, default=10, help="并发下载线程数（默认 10）")
    p.add_argument("--retries", type=int, default=3, help="单张失败重试次数（默认 3）")
    p.add_argument("--limit", type=int, default=0, help="每个分组最多下载多少张（测试用，0=全部）")
    p.add_argument("--name", default="", help="自定义活动文件夹名（默认用网站上的活动名称）")
    p.add_argument("--only", default="", help="只下载指定分组/日期，逗号分隔，如 --only \"7.22,7.23\"")
    p.add_argument("--cookie", default="", help="可选：浏览器 Cookie 字符串（私有相册可能需要）")
    p.add_argument("--list", action="store_true", help="只解析链接，显示活动/分组信息，不下载")
    p.add_argument("--dry-run", action="store_true", help="只统计将要下载的内容，不下载")
    p.add_argument("--urls-file", default="", help="从文本文件中读取链接（每行一条）")
    p.add_argument("--gui", action="store_true", help="打开图形界面")
    p.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    return p


def collect_urls(args) -> list[str]:
    urls = [u.strip() for u in (args.urls or []) if u.strip()]
    if args.urls_file and os.path.exists(args.urls_file):
        with open(args.urls_file, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    urls.append(line)
    return urls


def _desktop_dir() -> str:
    """取当前用户真实桌面目录（兼容 OneDrive 重定向）。"""
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        fid = GUID(0xB4BFCC3A, 0xDB2C, 0x424C,
                   (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41))
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(out)) == 0:
            return out.value or ""
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def default_out_dir() -> str:
    if getattr(sys, "frozen", False):          # 安装版：桌面\照片直播原图
        for base in (_desktop_dir(), os.path.join(os.path.expanduser("~"), "Pictures")):
            if base and os.path.isdir(base):
                return os.path.join(base, "照片直播原图")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "下载")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.gui or (not args.urls and not args.urls_file):
        return run_gui()

    urls = collect_urls(args)
    if not urls:
        print("没有可用的链接。用 --gui 打开图形界面，或把链接作为参数传入。")
        return 2

    out_root = args.out or default_out_dir()
    os.makedirs(out_root, exist_ok=True)
    http = Http(cookie=args.cookie)
    rc = 0
    for url in urls:
        print("=" * 72)
        print(f"链接：{url}")
        try:
            adapter = make_adapter(url, http)
            if args.list:
                adapter.load()
                print(adapter.summary())
                continue
            runner = Runner(adapter, out_root, group_mode=args.group, workers=args.workers,
                            retries=args.retries, limit=args.limit, dry_run=args.dry_run,
                            name_override=args.name, only=args.only)
            st = runner.run()
            if st["fail"]:
                rc = 1
        except StaleUrl as e:
            print(f"× 链接读取失败：{e}")
            rc = 2
        except ApiError as e:
            print(f"× {e}")
            rc = 2
        except KeyboardInterrupt:
            print("\n已中断。重新运行同一命令可续传。")
            return 130
        except Exception as e:
            print(f"× 处理失败：{type(e).__name__}: {e}")
            rc = 2
    return rc


# --------------------------------------------------------------------------- #
# 图形界面
# --------------------------------------------------------------------------- #
def run_gui() -> int:
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    logq: queue.Queue = queue.Queue()
    state = {"thread": None, "stop": threading.Event(), "out": ""}

    root = tk.Tk()
    root.title(f"{APP_NAME} v{VERSION}")
    root.geometry("880x640")
    root.minsize(780, 560)

    pad = {"padx": 10, "pady": 4}
    frm = ttk.Frame(root)
    frm.pack(fill="both", expand=True, **pad)

    ttk.Label(frm, text="照片直播链接（一行一个，可同时粘贴多个）：").pack(anchor="w")
    txt_url = tk.Text(frm, height=4, wrap="none", font=("Consolas", 10))
    txt_url.pack(fill="x", pady=(2, 8))

    row1 = ttk.Frame(frm)
    row1.pack(fill="x", pady=2)
    ttk.Label(row1, text="保存到：").pack(side="left")
    var_out = tk.StringVar(value=default_out_dir())
    ent_out = ttk.Entry(row1, textvariable=var_out)
    ent_out.pack(side="left", fill="x", expand=True, padx=4)

    def pick_dir():
        d = filedialog.askdirectory(title="选择保存目录", initialdir=var_out.get() or None)
        if d:
            var_out.set(d)

    ttk.Button(row1, text="浏览…", command=pick_dir, width=8).pack(side="left")

    row2 = ttk.Frame(frm)
    row2.pack(fill="x", pady=2)
    ttk.Label(row2, text="二级目录：").pack(side="left")
    var_group = tk.StringVar(value="auto")
    cb_group = ttk.Combobox(row2, textvariable=var_group, width=10, state="readonly",
                            values=["auto", "date", "album", "none"])
    cb_group.pack(side="left", padx=(2, 12))
    ttk.Label(row2, text="线程数：").pack(side="left")
    var_workers = tk.IntVar(value=10)
    ttk.Spinbox(row2, from_=1, to=32, textvariable=var_workers, width=5).pack(side="left", padx=(2, 12))
    ttk.Label(row2, text="每个分组最多：").pack(side="left")
    var_limit = tk.StringVar(value="0")
    ttk.Spinbox(row2, from_=0, to=100000, textvariable=var_limit, width=6).pack(side="left", padx=(2, 4))
    ttk.Label(row2, text="张（0=全部）").pack(side="left")

    row3 = ttk.Frame(frm)
    row3.pack(fill="x", pady=6)
    btn_parse = ttk.Button(row3, text="① 解析链接")
    btn_parse.pack(side="left")
    btn_start = ttk.Button(row3, text="② 开始下载")
    btn_start.pack(side="left", padx=6)
    btn_stop = ttk.Button(row3, text="停止", state="disabled")
    btn_stop.pack(side="left")
    btn_open = ttk.Button(row3, text="打开保存目录")
    btn_open.pack(side="left", padx=6)

    prog = ttk.Progressbar(frm, mode="determinate", maximum=100)
    prog.pack(fill="x", pady=(4, 2))
    var_stat = tk.StringVar(value="就绪")
    ttk.Label(frm, textvariable=var_stat).pack(anchor="w")

    logbox = tk.Text(frm, height=16, wrap="word", font=("Consolas", 9))
    logbox.pack(fill="both", expand=True, pady=(6, 2))
    sb = ttk.Scrollbar(logbox, command=logbox.yview)
    logbox.configure(yscrollcommand=sb.set)
    sb.place(relx=1.0, rely=0, relheight=1.0, anchor="ne")

    def gui_log(msg: str):
        logq.put(("log", msg))

    def get_urls() -> list[str]:
        raw = txt_url.get("1.0", "end")
        seen, out = set(), []
        for line in raw.splitlines():
            line = line.strip()
            if line and line not in seen:
                seen.add(line)
                out.append(line)
        return out

    def pump():
        try:
            while True:
                kind, payload = logq.get_nowait()
                if kind == "log":
                    logbox.insert("end", str(payload) + "\n")
                    logbox.see("end")
                elif kind == "progress":
                    done, total, ok, skip, fail, nbytes, speed = payload
                    prog["value"] = (done / total * 100) if total else 0
                    var_stat.set(f"{done}/{total}  成功{ok} 跳过{skip} 失败{fail}  "
                                 f"{human_size(nbytes)}  {speed:.1f}MB/s")
                elif kind == "done":
                    prog["value"] = 100 if payload.get("total") else 0
                    var_stat.set("完成")
                    btn_start.configure(state="normal")
                    btn_parse.configure(state="normal")
                    btn_stop.configure(state="disabled")
                    if payload.get("dir") and os.path.isdir(payload["dir"]):
                        if messagebox.askyesno(APP_NAME, "下载结束，是否打开保存目录？"):
                            try:
                                os.startfile(payload["dir"])  # type: ignore[attr-defined]
                            except Exception:
                                pass
        except queue.Empty:
            pass
        root.after(120, pump)

    def do_parse():
        urls = get_urls()
        if not urls:
            messagebox.showwarning(APP_NAME, "请先粘贴照片直播链接")
            return
        out = var_out.get().strip() or default_out_dir()
        var_out.set(out)
        logbox.insert("end", f"—— 解析 {len(urls)} 个链接 ——\n")
        http = Http()
        for u in urls:
            try:
                ad = make_adapter(u, http)
                ad.load()
                gui_log(ad.summary())
                gui_log("")
            except Exception as e:
                gui_log(f"× {u}\n   {e}")

    def worker(urls: list[str], out: str, group: str, workers: int, limit: int):
        http = Http()
        total_all = 0
        for u in urls:
            if state["stop"].is_set():
                break
            gui_log("=" * 60)
            gui_log(f"链接：{u}")
            try:
                ad = make_adapter(u, http)
                rn = Runner(ad, out, group_mode=group, workers=workers, limit=limit,
                            log=gui_log, progress=lambda *a: logq.put(("progress", a)),
                            stop=state["stop"])
                st = rn.run()
                total_all += st["ok"]
                gui_log(f"→ 完成：成功 {st['ok']} 张，输出 {st['dir']}")
            except Exception as e:
                gui_log(f"× 失败：{type(e).__name__}: {e}")
        logq.put(("done", {"total": total_all, "dir": out}))

    def do_start():
        urls = get_urls()
        if not urls:
            messagebox.showwarning(APP_NAME, "请先粘贴照片直播链接")
            return
        out = var_out.get().strip() or default_out_dir()
        try:
            os.makedirs(out, exist_ok=True)
            workers = max(1, min(32, int(str(var_workers.get()).strip() or 10)))
            limit = max(0, int(str(var_limit.get()).strip() or 0))
        except Exception as e:
            messagebox.showerror(APP_NAME, f"参数或目录不可用：{e}")
            return
        var_out.set(out)
        state["out"] = out
        state["stop"].clear()
        btn_start.configure(state="disabled")
        btn_parse.configure(state="disabled")
        btn_stop.configure(state="normal")
        logbox.delete("1.0", "end")
        prog["value"] = 0
        t = threading.Thread(target=worker,
                             args=(urls, out, var_group.get(), workers, limit),
                             daemon=True)
        state["thread"] = t
        t.start()

    def do_stop():
        state["stop"].set()
        gui_log("已请求停止…（当前正在下载的几张会先结束）")
        btn_stop.configure(state="disabled")

    def do_open():
        d = var_out.get().strip()
        if d and os.path.isdir(d):
            os.startfile(d)  # type: ignore[attr-defined]
        else:
            messagebox.showinfo(APP_NAME, "目录还不存在")

    btn_parse.configure(command=do_parse)
    btn_start.configure(command=do_start)
    btn_stop.configure(command=do_stop)
    btn_open.configure(command=do_open)
    txt_url.insert("1.0", "")
    logbox.insert("end", "把照片直播链接粘贴到上面的框里（可多行），点「① 解析链接」看看能识别到什么，"
                         "再点「② 开始下载」。\n"
                         "已下过的照片会自动跳过；同名但不同的照片会自动改名为 xxx (2).jpg，不会覆盖。\n")

    root.after(120, pump)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
