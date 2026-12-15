"""Emby 缺集订阅：用 Emby 现存集 与 TMDB 已播集 求差集，自动订阅缺失季。

与旧版 EmbyMissingSubscribe 的差异：
- 不依赖 Emby 服务端 /Shows/Missing（那要求 Series 抓取器为 TheTVDB，TMDB 抓取器下恒为空）；
- 直接读 Emby 单集列表（不把 Virtual 占位算作已有），与 TMDB 的"已播出"集号对比；
- 订阅用宿主 v3 的 media_source=TMDB + media_id=TMDB ID（旧版传 tmdbid= 会被 v3 拒绝）；
- 按 (剧集, 季, 已播集号集合) 做签名：新集播出后会自动重新判断是否要订阅；
- /scan 在后台线程执行（同步扫描会超过网关 600 秒判 504），进度用 /status 查。
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

from apscheduler.triggers.cron import CronTrigger

from app.chain.subscribe import SubscribeChain
from app.helper.mediaserver import MediaServerHelper
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.schemas.types import MediaSource, MediaType, NotificationType
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

# 同一进程内只允许一轮扫描（定时与手动触发撞车时直接跳过后者）
_SCAN_LOCK = threading.Lock()


def _to_int(value: Any) -> Optional[int]:
    """把字符串/数字安全转换成整数，无效返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _provider_tmdb_id(item: dict) -> Optional[int]:
    """读取 Emby 条目的 TMDB ID（ProviderIds 键名大小写不固定）。"""
    ids = item.get("ProviderIds") or {}
    if not isinstance(ids, dict):
        return None
    for key, value in ids.items():
        if str(key).lower() == "tmdb":
            return _to_int(value)
    return None


def _is_virtual(item: dict) -> bool:
    """Emby "显示缺失集"生成的占位条目不算已有文件。"""
    return str(item.get("LocationType") or "").lower() == "virtual" or bool(item.get("IsMissing"))


class EmbyMissingSubscribe(_PluginBase):
    """扫描 Emby 剧集库，按 TMDB 已播集找出缺集并创建订阅。"""

    plugin_name = "Emby 缺集订阅（TMDB）"
    plugin_desc = "读取 Emby 现有单集，按 TMDB 已播集判断缺失剧集，自动创建季度订阅"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/Emby.png"
    plugin_version = "1.0.0"
    plugin_author = "KingNuoNuo"
    author_url = "https://github.com/KingNuoNuo"
    plugin_config_prefix = "embymissingsubscribe_"
    plugin_order = 20
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._enabled = False
        self._notify = True
        self._onlyonce = False
        self._cron = ""
        self._mediaservers: List[str] = []
        self._libraries: List[str] = []
        self._skip_future = True
        self._air_buffer_days = 1
        self._include_specials = False
        self._only_existing_seasons = False
        self._subscribe_full_season = False
        self._max_subscribe_per_scan = 20
        self._stop_event = threading.Event()
        self._tmdb: Optional[TmdbApi] = None
        self._subscribe_chain: Optional[SubscribeChain] = None
        self._running = False
        self._progress: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置并更新运行状态。"""
        config = config or {}
        self._enabled = bool(config.get("enabled", True))
        self._notify = bool(config.get("notify", True))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._cron = str(config.get("cron") or "").strip()
        self._mediaservers = [str(x) for x in (config.get("mediaservers") or []) if x]
        self._libraries = [str(x) for x in (config.get("libraries") or []) if x]
        self._skip_future = bool(config.get("skip_future", True))
        self._air_buffer_days = _to_int(config.get("air_buffer_days", 1)) or 0
        self._include_specials = bool(config.get("include_specials", False))
        self._only_existing_seasons = bool(config.get("only_existing_seasons", False))
        self._subscribe_full_season = bool(config.get("subscribe_full_season", False))
        self._max_subscribe_per_scan = _to_int(config.get("max_subscribe_per_scan", 20)) or 20
        self._stop_event = threading.Event()
        self._tmdb = None
        self._subscribe_chain = None
        self._running = False
        self._progress = {}
        if self._onlyonce:
            self._onlyonce = False
            cfg = dict(config)
            cfg["onlyonce"] = False
            self.update_config(cfg)
            if self._enabled:
                threading.Thread(target=self.scan_missing, name="embymissing-scan", daemon=True).start()
            else:
                logger.warning("Emby 缺集订阅：插件未启用，忽略立即扫描")

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self) -> None:
        """请求正在进行的扫描尽快结束。"""
        self._stop_event.set()

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """启用且配置 cron 时注册定时扫描。"""
        if not self._enabled or not self._cron:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except ValueError as err:
            logger.error(f"Emby 缺集订阅：cron 表达式无效：{err}")
            return []
        return [{
            "id": f"{self.__class__.__name__}.Scan",
            "name": "Emby 缺集订阅扫描",
            "trigger": trigger,
            "func": self.scan_missing,
            "kwargs": {},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/scan",
                "endpoint": self.api_scan,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即扫描 Emby 缺集并订阅",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询扫描进度与最近结果",
            },
        ]

    def api_scan(self) -> Dict[str, Any]:
        """手动触发扫描：后台线程执行，立即返回，进度用 /status 查。"""
        if not self._enabled:
            return {"success": False, "message": "插件未启用", "running": False}
        if self._running:
            return {"success": False, "message": "已有扫描在进行", "running": True}
        threading.Thread(target=self.scan_missing, name="embymissing-scan", daemon=True).start()
        return {"success": True, "message": "已开始扫描", "running": True}

    def api_status(self) -> Dict[str, Any]:
        """返回扫描进度与最近一次结果摘要。"""
        return {
            "success": True,
            "data": {
                "running": self._running,
                "progress": self._progress,
                "last_scan": self.get_data("last_scan") or {},
                "last_report": self.get_data("last_report") or {},
            },
        }

    # ------------------------------------------------------------------
    # 表单 / 详情页
    # ------------------------------------------------------------------
    def _emby_server_names(self) -> List[str]:
        try:
            helper = MediaServerHelper()
            configs = helper.get_configs()
            return sorted(
                name for name, conf in (configs or {}).items()
                if str(getattr(conf, "type", "")).lower() == "emby" and getattr(conf, "enabled", True)
            )
        except Exception:  # noqa: BLE001
            return []

    def _emby_library_items(self) -> List[Dict[str, str]]:
        """读取各 Emby 服务器实际的剧集库，供表单勾选（value=库名）。"""
        items: List[Dict[str, str]] = []
        try:
            helper = MediaServerHelper()
            services = helper.get_services(type_filter="emby", name_filters=self._mediaservers or None)
        except Exception:  # noqa: BLE001
            return items
        for server_name, service in (services or {}).items():
            instance = getattr(service, "instance", None)
            if instance is None or (hasattr(instance, "is_inactive") and instance.is_inactive()):
                continue
            libs = self._emby_get(instance, "Library/VirtualFolders") or []
            names = sorted({str(l.get("Name") or "") for l in libs if isinstance(l, dict) and str(l.get("CollectionType") or "").lower() == "tvshows" and l.get("Name")})
            for name in names:
                items.append({"title": f"{server_name}: {name}", "value": name})
        return items

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        servers = self._emby_server_names()
        library_items = self._emby_library_items()
        form = [{
            "component": "VForm",
            "content": [
                {"component": "VRow", "content": [
                    self._col([{"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]),
                    self._col([{"component": "VSwitch", "props": {"model": "notify", "label": "扫描完成后通知"}}]),
                    self._col([{"component": "VSwitch", "props": {"model": "onlyonce", "label": "保存后立即扫描一次"}}]),
                ]},
                {"component": "VRow", "content": [
                    self._col([{"component": "VCronField", "props": {"model": "cron", "label": "定时扫描周期", "placeholder": "5 位 cron 表达式，留空不定时"}}], md=4),
                ]},
                {"component": "VRow", "content": [
                    self._col([{"component": "VSelect", "props": {"model": "mediaservers", "label": "Emby 服务器", "items": servers, "multiple": True, "chips": True, "clearable": True, "hint": "留空表示全部已启用的 Emby 服务器", "persistent-hint": True}}], md=6),
                    self._col([{"component": "VSelect", "props": {"model": "libraries", "label": "Emby 媒体库", "items": library_items, "multiple": True, "chips": True, "clearable": True, "hint": "勾选要扫描的剧集库；留空表示全部剧集库", "persistent-hint": True}}], md=6),
                ]},
                {"component": "VRow", "content": [
                    self._col([{"component": "VSwitch", "props": {"model": "skip_future", "label": "跳过未播出集", "hint": "只统计已播出的 TMDB 集"}}]),
                    self._col([{"component": "VTextField", "props": {"model": "air_buffer_days", "label": "播出缓冲天数", "type": "number", "hint": "播出超过该天数才计入缺集", "persistent-hint": True}}]),
                ]},
                {"component": "VRow", "content": [
                    self._col([{"component": "VSwitch", "props": {"model": "include_specials", "label": "包含特别篇（第 0 季）"}}]),
                    self._col([{"component": "VSwitch", "props": {"model": "only_existing_seasons", "label": "只检查库中已有的季"}}]),
                ]},
                {"component": "VRow", "content": [
                    self._col([{"component": "VSwitch", "props": {"model": "subscribe_full_season", "label": "整季缺失也订阅", "hint": "关闭时只订阅「已有该季、缺其中几集」的条目；关闭可避免把整季未入库的老剧一次性全部订阅"}}], md=8),
                    self._col([{"component": "VTextField", "props": {"model": "max_subscribe_per_scan", "label": "单轮订阅上限", "type": "number", "hint": "一轮扫描最多新建多少个订阅，0 表示不限制", "persistent-hint": True}}], md=4),
                ]},
            ],
        }]
        defaults = {
            "libraries": self._normalized_libraries(library_items),
            "enabled": self._enabled,
            "notify": self._notify,
            "onlyonce": False,
            "cron": self._cron,
            "mediaservers": self._mediaservers,
            "skip_future": self._skip_future,
            "air_buffer_days": self._air_buffer_days,
            "include_specials": self._include_specials,
            "only_existing_seasons": self._only_existing_seasons,
            "subscribe_full_season": self._subscribe_full_season,
            "max_subscribe_per_scan": self._max_subscribe_per_scan,
        }
        return form, defaults

    def _normalized_libraries(self, library_items: List[Dict[str, str]]) -> List[str]:
        """把旧配置里的 emby-<库ID> 转成当前库名，避免勾选控件显示空。"""
        by_name = {item["value"] for item in library_items}
        out: List[str] = []
        for value in self._libraries:
            text = str(value)
            if text in by_name:
                out.append(text)
            elif "-" in text:
                lib_id = text.rsplit("-", 1)[-1]
                for item in library_items:
                    if item.get("value") == lib_id:
                        out.append(item["value"])
                        break
        return out

    @staticmethod
    def _col(content: List[dict], md: int = 4) -> dict:
        return {"component": "VCol", "props": {"cols": 12, "md": md}, "content": content}

    def get_page(self) -> List[dict]:
        """详情页：显示本次扫描涉及的 Emby 媒体库，以及按库分组的订阅结果。"""
        last = self.get_data("last_scan") or {}
        report = self.get_data("last_report") or {}
        content: List[dict] = [{
            "component": "VBtn",
            "props": {"color": "primary", "prepend-icon": "mdi-magnify-scan"},
            "text": "立即扫描",
            "events": {"click": {"api": f"plugin/{self.__class__.__name__}/scan", "method": "post", "params": {}}},
        }]
        if last:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "class": "mb-2", "density": "compact",
                "text": f"上次扫描：{last.get('time', '')}，扫描 {last.get('series', 0)} 部剧，发现缺集 {last.get('missing', 0)} 部，新建订阅 {last.get('subscribed', 0)} 个"}})
        else:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "class": "mb-2", "density": "compact", "text": "还没有扫描记录，点击「立即扫描」或等待定时扫描。"}})

        # 本次扫描覆盖的媒体库（来自 last_scan / last_report，兼容旧数据）
        libs = last.get("libraries") or report.get("libraries") or []
        server_libs = report.get("server_libraries") or []
        if server_libs or libs:
            lines = ["本次扫描的媒体库："] + [f"· {x}" for x in (server_libs or libs)]
            content.append({"component": "VAlert", "props": {
                "type": "success", "variant": "tonal", "class": "mb-2", "density": "compact",
                "text": "\n".join(lines),
            }})

        # 按媒体库分组的订阅结果
        items = report.get("items") or []
        if items:
            groups: Dict[str, List[dict]] = {}
            for it in items:
                lib = str(it.get("library") or "未知库")
                groups.setdefault(lib, []).append(it)
            for lib, rows in groups.items():
                content.append({"component": "div", "props": {"class": "text-subtitle-2 mt-3 mb-1"}, "text": f"📁 {lib}"})
                for it in rows[:50]:
                    mark = "✅" if it.get("ok") else "⏭️"
                    content.append({"component": "div", "props": {"class": "text-body-2"},
                        "text": f"{mark} {it.get('series')} S{int(it.get('season') or 0):02d}（TMDB:{it.get('tmdb_id')}，缺 {len(it.get('missing') or [])} 集）"})
        else:
            for line in (report.get("subscribed") or [])[:50]:
                content.append({"component": "div", "props": {"class": "text-body-2"}, "text": line})
        return content

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------
    def scan_missing(self) -> Dict[str, Any]:
        """入口：遍历已配置的 Emby 服务器，按库比对缺集并订阅。"""
        if not _SCAN_LOCK.acquire(blocking=False):
            logger.info("Emby 缺集订阅：已有扫描在进行，跳过本次")
            return {"success": False, "message": "已有扫描在进行"}
        self._running = True
        try:
            return self._scan_locked()
        finally:
            self._running = False
            _SCAN_LOCK.release()

    def _scan_locked(self) -> Dict[str, Any]:
        if not self._enabled:
            return {"success": False, "message": "插件未启用"}
        helper = MediaServerHelper()
        services = helper.get_services(type_filter="emby", name_filters=self._mediaservers or None)
        if not services:
            logger.warning("Emby 缺集订阅：未找到可用的 Emby 服务器")
            return {"success": False, "message": "未找到可用的 Emby 服务器"}

        history: dict = self.get_data("history") or {}
        result = {"series": 0, "missing": 0, "subscribed": [], "skipped": [],
                  "libraries": [], "server_libraries": [], "items": []}
        self._progress = {"time": self._now(), "library": "", "series": 0, "subscribed": 0, "libraries": []}
        for server_name, service in services.items():
            if service.instance is None or service.instance.is_inactive():
                logger.warning(f"Emby 缺集订阅：服务器 {server_name} 未连接，跳过")
                continue
            try:
                self._scan_server(server_name, service, history, result)
            except Exception as err:  # noqa: BLE001
                logger.error(f"Emby 缺集订阅：扫描 {server_name} 出错：{err}", exc_info=True)

        self.save_data("history", history)
        self.save_data("last_scan", {
            "time": self._now(), "series": result["series"], "missing": result["missing"],
            "subscribed": len(result["subscribed"]), "libraries": result.get("libraries", []),
        })
        self.save_data("last_report", {
            "subscribed": result["subscribed"],
            "skipped": result["skipped"][:100],
            "libraries": result.get("libraries", []),
            "server_libraries": result.get("server_libraries", []),
            "items": result.get("items", [])[-100:],
        })

        if self._notify and result["subscribed"]:
            lines = [f"本次新增 {len(result['subscribed'])} 个订阅："] + [f"· {x}" for x in result["subscribed"][:10]]
            if len(result["subscribed"]) > 10:
                lines.append(f"... 共 {len(result['subscribed'])} 个")
            self.post_message(mtype=NotificationType.SiteMessage, title="【Emby 缺集订阅】", text="\n".join(lines))
        logger.info(f"Emby 缺集订阅：扫描完成，检查 {result['series']} 部剧，缺 {result['missing']} 部，新增订阅 {len(result['subscribed'])} 个")
        return {"success": True, "series": result["series"], "missing": result["missing"], "subscribed": result["subscribed"], "skipped": result["skipped"][:100]}

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _emby_get(self, instance: Any, path: str, params: Optional[dict] = None) -> Any:
        """经宿主 Emby 实例发 GET 请求并解析 JSON。"""
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"[HOST]emby/{path}?{query + '&' if query else ''}api_key=[APIKEY]"
        resp = instance.get_data(url)
        if resp is None:
            return None
        try:
            if getattr(resp, "status_code", 200) >= 300:
                return None
            return resp.json()
        except Exception:  # noqa: BLE001
            return None
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

    def _scan_server(self, server_name: str, service: Any, history: dict, result: dict) -> None:
        instance = service.instance
        libs = self._emby_get(instance, "Library/VirtualFolders") or []
        tv_libs = {}
        for lib in libs:
            if str(lib.get("CollectionType") or "").lower() != "tvshows":
                continue
            name = str(lib.get("Name") or "")
            lib_id = str(lib.get("ItemId") or "")
            if self._libraries and not self._library_selected(server_name, name, lib_id):
                continue
            tv_libs[lib_id] = name
        if not tv_libs:
            logger.warning(f"Emby 缺集订阅：{server_name} 没有找到剧集库" + ("（请检查媒体库筛选配置）" if self._libraries else ""))
            return

        for lib_id, lib_name in tv_libs.items():
            series_list = self._iter_series(instance, lib_id)
            logger.info(f"Emby 缺集订阅：{lib_name} 共 {len(series_list)} 部剧")
            result.setdefault("server_libraries", []).append(f"{server_name} / {lib_name}")
            if lib_name not in result.setdefault("libraries", []):
                result["libraries"].append(lib_name)
            result.setdefault("items", [])
            self._progress = {"time": self._now(), "library": lib_name, "series": len(series_list), "subscribed": len(result["subscribed"])}
            for series in series_list:
                if self._stop_event.is_set():
                    return
                try:
                    self._check_series(server_name, instance, lib_name, series, history, result)
                except Exception as err:  # noqa: BLE001
                    logger.warning(f"Emby 缺集订阅：{series.get('Name')} 检查失败：{err}")
                if self._max_subscribe_per_scan and len(result["subscribed"]) >= self._max_subscribe_per_scan:
                    logger.info(f"Emby 缺集订阅：已达到单轮订阅上限 {self._max_subscribe_per_scan}，本轮提前结束")
                    return

    def _library_selected(self, server_name: str, lib_name: str, lib_id: str) -> bool:
        """是否选中该库：兼容库名、库 ID、旧配置的 "<服务器>-<库ID>" 三种写法。"""
        candidates = {lib_name, lib_id, f"{server_name}-{lib_id}"}
        return any(str(v) in candidates for v in self._libraries)

    def _iter_series(self, instance: Any, library_id: str) -> List[dict]:
        out: List[dict] = []
        start = 0
        page = 200
        seen: set = set()
        while True:
            data = self._emby_get(instance, "Items", {
                "ParentId": library_id, "Recursive": "true", "IncludeItemTypes": "Series",
                "Fields": "ProviderIds,ProductionYear", "StartIndex": start, "Limit": page,
                "SortBy": "SortName", "EnableImages": "false", "EnableTotalRecordCount": "false",
            }) or {}
            items = [x for x in (data.get("Items") or []) if isinstance(x, dict)]
            fresh = [x for x in items if str(x.get("Id") or "") not in seen]
            seen.update(str(x.get("Id") or "") for x in fresh)
            out.extend(fresh)
            if len(items) < page or not fresh:
                break
            start += page
        return out

    def _tmdb_api(self) -> TmdbApi:
        if self._tmdb is None:
            self._tmdb = TmdbApi(language="zh-CN")
        return self._tmdb

    def _subscribe_chain_get(self) -> SubscribeChain:
        if self._subscribe_chain is None:
            self._subscribe_chain = SubscribeChain()
        return self._subscribe_chain

    def _check_series(self, server_name: str, instance: Any, lib_name: str, series: dict, history: dict, result: dict) -> None:
        series_id = str(series.get("Id") or "")
        series_name = str(series.get("Name") or "")
        tmdb_id = _provider_tmdb_id(series)
        result["series"] += 1
        if not tmdb_id:
            return
        # Emby 现有单集（不含 Virtual 占位）
        eps = self._emby_get(instance, f"Shows/{quote(series_id, safe='')}/Episodes", {
            "Fields": "ParentIndexNumber,IndexNumber,LocationType,IsMissing,ProviderIds",
            "IsMissing": "false", "EnableImages": "false",
        }) or {}
        existing: Dict[int, set] = {}
        for ep in eps.get("Items") or []:
            if not isinstance(ep, dict) or _is_virtual(ep):
                continue
            season = _to_int(ep.get("ParentIndexNumber"))
            number = _to_int(ep.get("IndexNumber"))
            if season is None or number is None:
                continue
            existing.setdefault(season, set()).add(number)

        # TMDB 剧季信息
        try:
            details = self._tmdb_api().tv.details(tmdb_id)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"Emby 缺集订阅：TMDB {tmdb_id} ({series_name}) 查询失败：{err}")
            return
        seasons = details.get("seasons") or []
        for season_info in seasons:
            if self._stop_event.is_set():
                return
            season = _to_int(season_info.get("season_number"))
            if season is None:
                continue
            if not self._include_specials and season == 0:
                continue
            if self._only_existing_seasons and season not in existing:
                continue
            try:
                season_detail = self._tmdb_api().season_obj.details(tmdb_id, season)
            except Exception as err:  # noqa: BLE001
                logger.debug(f"Emby 缺集订阅：TMDB {tmdb_id} S{season} 查询失败：{err}")
                continue
            aired = self._aired_episode_numbers(season_detail)
            if not aired:
                continue
            have = existing.get(season, set())
            missing = sorted(aired - have)
            if not missing:
                continue
            # 整季缺失：库里完全没有该季的行；默认只提示不订阅
            full_missing = season not in existing
            if full_missing and not self._subscribe_full_season:
                result["skipped"].append(f"{series_name} S{season:02d} (TMDB:{tmdb_id}, 整季缺失, 缺 {len(missing)} 集)")
                continue
            result["missing"] += 1
            signature = f"S{season}:" + ",".join(str(x) for x in missing)
            key = f"{server_name}:{series_id}:{season}"
            prev = history.get(key) or {}
            if prev.get("signature") == signature and prev.get("subscribed"):
                continue
            desc = f"{series_name} S{season:02d} (TMDB:{tmdb_id}, 缺 {len(missing)} 集)"
            sub_id = self._subscribe(series_name, series, tmdb_id, season, result)
            item = {
                "server": server_name, "library": lib_name, "series": series_name,
                "season": season, "tmdb_id": tmdb_id, "missing": missing,
            }
            if sub_id:
                result["subscribed"].append(desc)
                result.setdefault("items", []).append({**item, "ok": True, "subscribe_id": sub_id})
                history[key] = {"signature": signature, "season": season, "tmdb_id": tmdb_id, "missing": missing, "subscribe_id": sub_id, "time": self._now()}
                logger.info(f"Emby 缺集订阅：[{server_name}/{lib_name}] 订阅成功：{desc}")
            else:
                result.setdefault("items", []).append({**item, "ok": False, "subscribe_id": 0})
                history[key] = {"signature": signature, "season": season, "tmdb_id": tmdb_id, "missing": missing, "subscribe_id": 0, "time": self._now()}
                result["skipped"].append(desc)
                logger.info(f"Emby 缺集订阅：[{server_name}/{lib_name}] 订阅跳过：{desc}")

    def _aired_episode_numbers(self, season_detail: dict) -> set:
        """TMDB 某季中已播出的集号集合。"""
        today = date.today()
        cutoff = today - timedelta(days=self._air_buffer_days) if self._skip_future else None
        out: set = set()
        for ep in (season_detail or {}).get("episodes") or []:
            number = _to_int(ep.get("episode_number"))
            if number is None:
                continue
            if cutoff is not None:
                air = str(ep.get("air_date") or "")
                if air:
                    try:
                        y, m, d = [int(x) for x in air.split("-")[:3]]
                        if date(y, m, d) > cutoff:
                            continue
                    except (ValueError, TypeError):
                        pass
            out.add(number)
        return out

    def _subscribe(self, title: str, series: dict, tmdb_id: int, season: int, result: dict) -> Optional[int]:
        """用宿主 v3 的媒体身份（TMDB）创建季度订阅。"""
        try:
            sid, msg = self._subscribe_chain_get().add(
                title=title,
                year=str(series.get("ProductionYear") or ""),
                mtype=MediaType.TV,
                season=season,
                media_source=MediaSource.TMDB,
                media_id=str(tmdb_id),
                exist_ok=True,
                message=False,
                username="Emby 缺集订阅",
            )
            if sid:
                return int(sid)
            logger.info(f"Emby 缺集订阅：创建订阅失败 {title} S{season:02d} - {msg}")
            return None
        except Exception as err:  # noqa: BLE001
            logger.error(f"Emby 缺集订阅：创建订阅异常 {title} S{season:02d}：{err}", exc_info=True)
            return None
