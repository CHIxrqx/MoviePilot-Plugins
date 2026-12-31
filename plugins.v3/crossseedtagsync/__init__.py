import hashlib
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import qbittorrentapi

from app.helper.downloader import DownloaderHelper
from app.log import logger
from app.plugins import _PluginBase


class CrossSeedTagSync(_PluginBase):
    plugin_name = "跨实例辅种标签同步"
    plugin_desc = "双向同步两个 qBittorrent 实例中内容相同辅种的指定标签，并支持触发标签联动追加标签（仅支持 qBittorrent）"
    plugin_icon = "https://raw.githubusercontent.com/CHIxrqx/MoviePilot-Plugins/main/icons/icon.CrossSeedTagSync.png"
    plugin_color = "#1976D2"
    plugin_version = "2.0.0"
    plugin_author = "CHIxrqx"
    author_url = "https://github.com/CHIxrqx"
    plugin_config_prefix = "crossseedtagsync_"
    plugin_order = 98
    auth_level = 1

    _enabled = False
    _src_downloader: Optional[str] = None
    _dst_downloader: Optional[str] = None
    _sync_tags = ""
    _tag_rules = ""
    _sync_interval = 30
    _ignore_exts = "nfo,srt,ass,ssa,sub,txt,jpg,jpeg,png,url,sfv,md5"
    _fp_cache: Dict[str, Tuple[int, str]] = {}

    def init_plugin(self, config: dict = None):
        config = config or {}

        self._enabled = bool(config.get("enabled", False))
        self._src_downloader = (config.get("src_downloader") or "").strip() or None
        self._dst_downloader = (config.get("dst_downloader") or "").strip() or None
        self._sync_tags = (config.get("sync_tags") or "").strip()
        self._tag_rules = (config.get("tag_rules") or "").strip()
        self._sync_interval = int(config.get("sync_interval") or 30)
        self._ignore_exts = (
            config.get("ignore_exts")
            or "nfo,srt,ass,ssa,sub,txt,jpg,jpeg,png,url,sfv,md5"
        ).strip()

        # 立即运行一次：保存后自动把开关复位，并异步执行一次
        if config.get("run_once"):
            logger.info("【辅种标签同步】已开启“立即运行一次”，2 秒后执行并自动关闭开关")
            config["run_once"] = False
            self.update_config(config)
            timer = threading.Timer(2.0, self._run_once_wrapper)
            timer.daemon = True
            timer.start()

    def _run_once_wrapper(self):
        try:
            self.sync_cross_seed_tags(force=True)
        except Exception as e:
            logger.error(f"【辅种标签同步】立即运行失败：{e}")

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        return [
            {
                "id": "CrossSeedTagSyncJob",
                "name": "跨实例辅种标签同步",
                "trigger": "interval",
                # V3 必须是函数对象，不能写成字符串
                "func": self.sync_cross_seed_tags,
                "kwargs": {"minutes": self._sync_interval},
            }
        ]

    # ================= 下载器列表与连接 =================

    def _attr_any(self, obj: Any, names: Tuple[str, ...]) -> Any:
        if obj is None:
            return None
        if isinstance(obj, dict):
            for n in names:
                v = obj.get(n)
                if v not in (None, ""):
                    return v
            if "config" in obj:
                return self._attr_any(obj.get("config"), names)
        else:
            for n in names:
                if hasattr(obj, n):
                    v = getattr(obj, n)
                    if v not in (None, ""):
                        return v
            if hasattr(obj, "config"):
                return self._attr_any(getattr(obj, "config"), names)
        return None

    def _is_qb_service(self, svc: Any) -> bool:
        if svc is None:
            return False
        t = self._attr_any(svc, ("type", "_type", "downloader_type"))
        if t is not None:
            ts = str(t).lower()
            return ("qb" in ts) or ("qbit" in ts)
        return True

    def _list_qb_downloaders(self) -> List[Dict[str, str]]:
        try:
            helper = DownloaderHelper()
            try:
                services = helper.get_services(type_filter="qbittorrent")
            except TypeError:
                services = helper.get_services()

            items: List[Dict[str, str]] = []
            if isinstance(services, dict):
                for name, svc in services.items():
                    if self._is_qb_service(svc):
                        items.append({"title": str(name), "value": str(name)})
            elif isinstance(services, (list, tuple)):
                for svc in services:
                    name = self._attr_any(svc, ("name", "id", "title"))
                    if name and self._is_qb_service(svc):
                        items.append({"title": str(name), "value": str(name)})
            return items
        except Exception as e:
            logger.error(f"【辅种标签同步】读取下载器列表失败：{e}")
            return []

    def _get_service_obj(self, name: str):
        helper = DownloaderHelper()
        svc = None

        if hasattr(helper, "get_service"):
            try:
                svc = helper.get_service(name=name, type_filter="qbittorrent")
            except TypeError:
                try:
                    svc = helper.get_service(name=name)
                except Exception:
                    svc = None
            except Exception:
                svc = None

        if svc:
            return svc

        try:
            services = helper.get_services()
        except Exception:
            services = None

        if isinstance(services, dict):
            return services.get(name)

        if isinstance(services, (list, tuple)):
            for s in services:
                if str(self._attr_any(s, ("name", "id", "title")) or "") == name:
                    return s
        return None

    def _get_qb_client_from_downloader(self, downloader_name: str) -> Optional[qbittorrentapi.Client]:
        if not downloader_name:
            return None

        svc = self._get_service_obj(downloader_name)
        if not svc:
            logger.error(f"【辅种标签同步】未找到下载器：{downloader_name}")
            return None

        if isinstance(svc, dict):
            inst = svc.get("instance")
            cfg = svc.get("config")
        else:
            inst = getattr(svc, "instance", None)
            cfg = getattr(svc, "config", None)

        # 1. 优先复用 MoviePilot 已建好的实例
        if inst is not None:
            if hasattr(inst, "torrents_info") and hasattr(inst, "torrents_add_tags"):
                return inst

            attrs = ("_client", "client", "qbc", "qbittorrent", "instance")
            if isinstance(inst, dict):
                for attr in attrs:
                    cli = inst.get(attr)
                    if cli is not None and hasattr(cli, "torrents_info"):
                        return cli
            else:
                for attr in attrs:
                    cli = getattr(inst, attr, None)
                    if cli is not None and hasattr(cli, "torrents_info"):
                        return cli

        if hasattr(svc, "torrents_info") and hasattr(svc, "torrents_add_tags"):
            return svc

        # 2. 从 config 解析 host
        source_for_host = cfg if cfg is not None else svc
        if source_for_host is None:
            logger.error(f"【辅种标签同步】下载器 {downloader_name} 的 config 为空")
            return None

        if hasattr(source_for_host, "__dict__"):
            keys = list(source_for_host.__dict__.keys())
        elif isinstance(source_for_host, dict):
            keys = list(source_for_host.keys())
        else:
            keys = [a for a in dir(source_for_host) if not a.startswith("_")]
        logger.info(f"【辅种标签同步】下载器 {downloader_name} 的 config 可用字段：{keys}")

        def get_val(names: Tuple[str, ...]):
            for name in names:
                if isinstance(source_for_host, dict):
                    v = source_for_host.get(name)
                else:
                    v = getattr(source_for_host, name, None)
                if v not in (None, ""):
                    return v
            return None

        host = get_val(("host", "_host", "url", "_url", "address", "webui_url", "qb_host"))
        port = get_val(("port", "_port"))
        username = get_val(("username", "_username", "user", "_user"))
        password = get_val(("password", "_password", "passwd"))

        host = str(host or "").strip()
        if not host:
            logger.error(f"【辅种标签同步】下载器 {downloader_name} 的 config 中未找到 host/url 字段")
            return None

        if not host.startswith(("http://", "https://")):
            host = "http://" + host

        if port:
            parsed = urlparse(host)
            if not parsed.port:
                netloc = parsed.netloc
                if ":" in netloc and not netloc.startswith("["):
                    host = f"{parsed.scheme}://[{parsed.hostname}]:{port}"
                else:
                    host = f"{parsed.scheme}://{netloc}:{port}"

        try:
            client = qbittorrentapi.Client(
                host=host,
                username=str(username or ""),
                password=str(password or ""),
                REQUESTS_ARGS={"timeout": (10, 30)},
            )
            client.auth_log_in()
            return client
        except Exception as e:
            logger.error(f"【辅种标签同步】连接下载器 {downloader_name} 失败：{e}")
            return None

    # ================= 表单 =================

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        downloader_items = self._list_qb_downloaders()

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "src_downloader",
                                            "label": "下载器A",
                                            "hint": "仅支持 qBittorrent",
                                            "persistent-hint": True,
                                            "items": downloader_items,
                                            "clearable": False,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "dst_downloader",
                                            "label": "下载器B",
                                            "hint": "仅支持 qBittorrent",
                                            "persistent-hint": True,
                                            "items": downloader_items,
                                            "clearable": False,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "sync_tags",
                                            "label": "直接双向同步的标签（多个用英文逗号分隔）",
                                            "hint": "这些标签会在两个实例间直接双向补齐；留空则不执行直接同步",
                                            "persistent-hint": True,
                                            "placeholder": "例如：辅种,已整理,test",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "tag_rules",
                                            "label": "触发标签联动规则（触发标签:目标标签，多个用英文逗号分隔）",
                                            "hint": "例如填 111:222，表示任一实例检测到标签111后，给两个下载器内同内容的所有辅种及当前种子添加222",
                                            "persistent-hint": True,
                                            "placeholder": "例如：111:222,已整理:完成",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "sync_interval",
                                            "label": "定时同步间隔（分钟）",
                                            "placeholder": "30",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "ignore_exts",
                                            "label": "计算指纹时忽略的扩展名",
                                            "placeholder": "nfo,srt,ass,ssa,sub,txt,jpg,jpeg,png,url,sfv,md5",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "run_once",
                                            "label": "立即运行一次（保存后自动关闭）",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "src_downloader": None,
            "dst_downloader": None,
            "sync_tags": "",
            "tag_rules": "",
            "sync_interval": 30,
            "ignore_exts": "nfo,srt,ass,ssa,sub,txt,jpg,jpeg,png,url,sfv,md5",
            "run_once": False,
        }

    def get_page(self) -> List[dict]:
        return []

    # ================= 核心逻辑：双向匹配、补齐与标签联动 =================

    @staticmethod
    def _split_tags(tags: Optional[str]) -> set:
        if not tags:
            return set()
        return {t.strip() for t in tags.split(",") if t.strip()}

    @staticmethod
    def _parse_tag_rules(raw: str) -> Dict[str, set]:
        """
        解析联动规则，如：
        111:222
        111=222
        111->222
        多个规则用逗号、分号或换行分隔
        """
        rules: Dict[str, set] = {}
        if not raw:
            return rules

        parts = re.split(r"[,;，；\n]+", raw)
        for part in parts:
            part = part.strip()
            if not part:
                continue
            m = re.match(r"^(.+?)\s*(?:->|=>|[:=>])\s*(.+)$", part)
            if not m:
                continue
            trigger = m.group(1).strip()
            target = m.group(2).strip()
            if trigger and target:
                rules.setdefault(trigger, set()).add(target)
        return rules

    def _ignore_ext_set(self) -> set:
        return {
            x.strip().lower().lstrip(".")
            for x in self._ignore_exts.split(",")
            if x.strip()
        }

    def _calc_fingerprint(self, qb: qbittorrentapi.Client, torrent, label: str) -> Optional[str]:
        cache_key = f"{label}_{torrent.hash}"
        total_size = int(getattr(torrent, "total_size", 0) or 0)
        cached = self._fp_cache.get(cache_key)
        if cached and cached[0] == total_size:
            return cached[1]

        try:
            files = qb.torrents_files(torrent_hash=torrent.hash)
        except Exception as e:
            logger.warning(f"【辅种标签同步】读取文件列表失败 {torrent.name}: {e}")
            return None

        ignore_exts = self._ignore_ext_set()
        items = []

        for f in files:
            name = f.get("name") or ""
            base = os.path.basename(name)
            ext = os.path.splitext(base)[1].lower().lstrip(".")
            if ext in ignore_exts:
                continue
            size = int(f.get("size") or 0)
            if size <= 0:
                continue
            items.append((base, size))

        if not items:
            return None

        items.sort()
        raw = json.dumps(items, separators=(",", ":"), ensure_ascii=False)
        fp = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        self._fp_cache[cache_key] = (total_size, fp)
        return fp

    def _build_index(self, client: qbittorrentapi.Client, label: str) -> Dict[str, List[Any]]:
        index: Dict[str, List[Any]] = {}
        torrents = client.torrents_info()
        logger.info(f"【辅种标签同步】{label} 种子数读取：{len(torrents)}")
        for t in torrents:
            fp = self._calc_fingerprint(client, t, label)
            if fp:
                index.setdefault(fp, []).append(t)
        logger.info(f"【辅种标签同步】{label} 有效内容指纹数：{len(index)}")
        return index

    def sync_cross_seed_tags(self, minutes: int = 30, force: bool = False, **kwargs):
        if not self._enabled and not force:
            return

        allowed_tags = {
            t.strip() for t in self._sync_tags.split(",") if t.strip()
        }
        tag_rules = self._parse_tag_rules(self._tag_rules)

        # 既没填同步标签，也没填联动规则，不触发
        if not allowed_tags and not tag_rules:
            logger.info("【辅种标签同步】未填写同步标签或联动规则，跳过本次同步")
            return

        if not self._src_downloader or not self._dst_downloader:
            logger.warning("【辅种标签同步】未选择下载器A 或下载器B")
            return

        if self._src_downloader == self._dst_downloader:
            logger.warning("【辅种标签同步】下载器A 与下载器B 不能选择同一个下载器")
            return

        try:
            logger.info(
                f"【辅种标签同步】开始连接下载器 A={self._src_downloader}, B={self._dst_downloader}，"
                f"直接同步标签={sorted(allowed_tags)}，联动规则={ {k: sorted(v) for k, v in tag_rules.items()} }"
            )
            client_a = self._get_qb_client_from_downloader(self._src_downloader)
            client_b = self._get_qb_client_from_downloader(self._dst_downloader)
        except Exception as e:
            logger.error(f"【辅种标签同步】连接 qB 失败：{e}")
            return

        if not client_a or not client_b:
            logger.error("【辅种标签同步】下载器A 或下载器B 连接失败，终止同步")
            return

        try:
            index_a = self._build_index(client_a, "下载器A")
            index_b = self._build_index(client_b, "下载器B")

            # 使用并集，兼容只有一个实例存在同内容辅种的情况
            all_fps = set(index_a.keys()) | set(index_b.keys())
            common_fps = set(index_a.keys()) & set(index_b.keys())
            logger.info(
                f"【辅种标签同步】内容指纹并集数：{len(all_fps)}，两边共同匹配数：{len(common_fps)}"
            )
            if not all_fps:
                return

            updated_a = 0
            updated_b = 0

            for fp in all_fps:
                torrents_a = index_a.get(fp, [])
                torrents_b = index_b.get(fp, [])
                all_torrents = list(torrents_a) + list(torrents_b)

                # ---------- 1. 原有的指定标签直接双向补齐 ----------
                if allowed_tags:
                    tags_a = set()
                    for t in torrents_a:
                        tags_a |= (self._split_tags(getattr(t, "tags", "")) & allowed_tags)

                    tags_b = set()
                    for t in torrents_b:
                        tags_b |= (self._split_tags(getattr(t, "tags", "")) & allowed_tags)

                    union_tags = tags_a | tags_b
                    if union_tags:
                        for t in torrents_a:
                            existing = self._split_tags(getattr(t, "tags", ""))
                            missing = union_tags - existing
                            if not missing:
                                continue
                            client_a.torrents_add_tags(
                                torrent_hashes=t.hash,
                                tags=",".join(sorted(missing)),
                            )
                            updated_a += 1
                            logger.info(f"【辅种标签同步】A 补齐标签：{t.name} <- {sorted(missing)}")

                        for t in torrents_b:
                            existing = self._split_tags(getattr(t, "tags", ""))
                            missing = union_tags - existing
                            if not missing:
                                continue
                            client_b.torrents_add_tags(
                                torrent_hashes=t.hash,
                                tags=",".join(sorted(missing)),
                            )
                            updated_b += 1
                            logger.info(f"【辅种标签同步】B 补齐标签：{t.name} <- {sorted(missing)}")

                # ---------- 2. 触发标签联动：检测到触发标签后，给两个下载器内所有同内容种子补目标标签 ----------
                if tag_rules:
                    present_tags = set()
                    for t in all_torrents:
                        present_tags |= self._split_tags(getattr(t, "tags", ""))

                    needed_tags = set()
                    matched_triggers = []
                    for trigger, targets in tag_rules.items():
                        if trigger in present_tags:
                            needed_tags |= targets
                            matched_triggers.append(trigger)

                    if needed_tags:
                        for t in torrents_a:
                            existing = self._split_tags(getattr(t, "tags", ""))
                            missing = needed_tags - existing
                            if not missing:
                                continue
                            client_a.torrents_add_tags(
                                torrent_hashes=t.hash,
                                tags=",".join(sorted(missing)),
                            )
                            updated_a += 1
                            logger.info(
                                f"【辅种标签同步】A 联动添加标签：{t.name} <- {sorted(missing)} "
                                f"(触发: {sorted(matched_triggers)})"
                            )

                        for t in torrents_b:
                            existing = self._split_tags(getattr(t, "tags", ""))
                            missing = needed_tags - existing
                            if not missing:
                                continue
                            client_b.torrents_add_tags(
                                torrent_hashes=t.hash,
                                tags=",".join(sorted(missing)),
                            )
                            updated_b += 1
                            logger.info(
                                f"【辅种标签同步】B 联动添加标签：{t.name} <- {sorted(missing)} "
                                f"(触发: {sorted(matched_triggers)})"
                            )

            logger.info(
                f"【辅种标签同步】完成，本次 A 更新 {updated_a} 个种子，B 更新 {updated_b} 个种子"
            )
        except Exception as e:
            logger.error(f"【辅种标签同步】同步过程出错：{e}")

    def stop_service(self):
        self._fp_cache.clear()