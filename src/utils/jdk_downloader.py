import os
import json
import re
import requests
from loguru import logger
from PyQt6.QtCore import QObject, pyqtSignal, QThread
from datetime import datetime
from urllib.parse import urljoin
import time
import threading
from utils.i18n_manager import i18n_manager
from typing import Dict, List, Optional, Tuple
from .download_mirrors import DownloadMirrors

# 确保国际化管理器被正确初始化
_ = i18n_manager.get_text


class VersionUpdateThread(QThread):
    """版本更新线程"""

    def __init__(self, downloader):
        super().__init__()
        self.downloader = downloader
        # 确保在线程中也能使用国际化
        self._ = i18n_manager.get_text

    def run(self):
        """拉取上游完整版本清单；成功后整体替换，失败则明确标记离线。

        旧实现逐个抓取 6 个厂商页面/接口、每个只补一个最新版本号，
        且没有信号通知界面，导致新版本永远不出现在列表里。
        """
        try:
            upstream = self.downloader._fetch_upstream_releases()
            payload = (
                self.downloader._apply_upstream_releases(upstream)
                if upstream
                else self.downloader._mark_offline()
            )
        except Exception as e:
            logger.error(_("log.error.fetch_failed").format(error=str(e)))
            payload = self.downloader._mark_offline()

        # 无论在线还是离线都要通知界面，避免 UI 停留在启动瞬间的旧清单。
        # 结果同时保存在 downloader 上：线程可能在 UI connect 之前就结束，
        # 那种情况下由 DownloadTab 主动 replay 补发，避免信号永久丢失。
        self.downloader._publish_versions(payload)


class JDKDownloader(QObject):
    """JDK下载管理器"""

    # 上游 API 的超时（秒）。实测国内访问 Adoptium / Azul 的接口需要 5~8 秒，
    # 原来写 5 秒会让整条链接解析必然超时，用户看到「找不到下载链接」。
    API_TIMEOUT = 12

    # 定义信号
    # 版本清单刷新完成：{"source": "api"|"builtin", "versions": {...}, "lts": [...]}
    versions_updated = pyqtSignal(object)
    download_progress = pyqtSignal(int, int)  # 当前大小，总大小
    download_complete = pyqtSignal(bool, str)  # 成功标志，消息

    def __init__(self, config_dir: str = None):
        """初始化下载器"""
        super().__init__()

        # 初始化版本更新线程
        self.update_thread = None

        # 已解析并验证过的下载链接：取消后立刻重下同一版本时不必再探一遍
        self._link_cache = {}

        # 基础版本列表（作为备选）
        self.base_versions = {
            "Oracle JDK": [
                "23",
                "22",
                "21",
                "20",
                "19",
                "18",
                "17",
                "16",
                "15",
                "14",
                "13",
                "12",
                "11",
                "10",
                "9",
                "8",
            ],
            "OpenJDK": [
                "23",
                "22",
                "21",
                "20",
                "19",
                "18",
                "17",
                "16",
                "15",
                "14",
                "13",
                "12",
                "11",
                "10",
                "9",
                "8",
            ],
            "Eclipse Temurin (Adoptium)": [
                "23",
                "22",
                "21",
                "20",
                "19",
                "18",
                "17",
                "16",
                "15",
                "14",
                "13",
                "12",
                "11",
                "10",
                "9",
                "8",
            ],
            "Microsoft OpenJDK": ["21", "17", "11", "8"],  # Microsoft 提供的主要LTS版本
            "Amazon Corretto": ["21", "17", "11", "8"],  # Corretto 主要支持LTS版本
            "Azul Zulu": [
                "23",
                "22",
                "21",
                "20",
                "19",
                "18",
                "17",
                "16",
                "15",
                "14",
                "13",
                "12",
                "11",
                "10",
                "9",
                "8",
            ],
        }

        # 内置清单只作为离线兜底：补齐到当前已发布版本，避免断网时列表停在 23。
        # 在线时整份清单会被上游 API 覆盖，因此这里无需随每次 JDK 发布再改代码。
        for _vendor, _versions in self.base_versions.items():
            _candidates = (
                ("25",)
                if _vendor in ("Microsoft OpenJDK", "Amazon Corretto")
                else ("27", "26", "25", "24")
            )
            for _new in _candidates:
                if _new not in _versions:
                    _versions.append(_new)
            _versions.sort(key=int, reverse=True)

        # 运行平台（只在此处取一次，供显示字段与 Adoptium API 参数复用）
        from .platform_manager import platform_manager

        self._runtime_os = platform_manager.system  # Windows / Linux / Darwin
        self._runtime_arch = platform_manager.get_arch()  # x64 / aarch64 / ...

        # 版本清单状态（后台线程写、UI 线程读，统一加锁）
        self._versions_lock = threading.Lock()
        self._last_update_payload = None
        self.version_source = "builtin"  # api | builtin
        self.lts_versions = {"8", "11", "17", "21", "25"}
        self.released_versions = {
            v for versions in self.base_versions.values() for v in versions
        }

        # 初始化版本信息缓存
        self.version_info_cache = {}

        # 初始化 API 配置
        self._init_api_config()

        # 连接语言变更信号
        i18n_manager.language_changed.connect(self._on_language_changed)

        self.config_dir = config_dir
        self.mirrors = DownloadMirrors(config_dir) if config_dir else None
        self.session = requests.Session()

    def _on_language_changed(self):
        """处理语言变更"""
        # 清除版本信息缓存
        self.version_info_cache.clear()

    def _init_api_config(self):
        """初始化 API 配置"""
        self.api_config = {
            "Oracle JDK": {
                "api_url": "https://www.oracle.com/java/technologies/downloads/archive/",
                "versions": self.base_versions["Oracle JDK"],
                "auth_required": True,
            },
            "OpenJDK": {
                "api_url": "https://jdk.java.net/archive/",
                "versions": self.base_versions["OpenJDK"],
                "auth_required": False,
            },
            "Eclipse Temurin (Adoptium)": {
                "api_url": "https://api.adoptium.net/v3/assets/latest/{version}/hotspot",
                "versions": self.base_versions["Eclipse Temurin (Adoptium)"],
                "auth_required": False,
            },
            "Microsoft OpenJDK": {
                "api_url": "https://aka.ms/download-jdk/",
                "versions": [],  # 在线同步时由上游 LTS 清单填充
                "auth_required": False,
            },
            "Amazon Corretto": {
                "api_url": "https://corretto.aws/downloads/latest/",
                "versions": self.base_versions["Amazon Corretto"],
                "auth_required": False,
            },
            "Azul Zulu": {
                "api_url": "https://api.azul.com/zulu/download/community/v1.0/",
                "versions": self.base_versions["Azul Zulu"],
                "auth_required": False,
            },
        }

        # 断开与内置清单的共享引用：后台线程只能整体替换，不能原地污染离线兜底数据
        for _cfg in self.api_config.values():
            _cfg["versions"] = list(_cfg["versions"])

        # 异步更新版本列表
        self._async_update_versions()

    def _async_update_versions(self):
        """启动一次上游同步，返回是否真的启动了新线程。

        旧实现会对正在跑的线程调用 quit() + wait()，但 run() 阻塞在
        requests.get 上、并不运行 Qt 事件循环，wait() 会把调用方（UI 线程）
        卡住数秒。这里改为「已有同步在跑就复用结果」，绝不阻塞调用方。
        """
        try:
            if self.update_thread and self.update_thread.isRunning():
                logger.debug("版本清单同步仍在进行，复用本次结果")
                return False
            self.update_thread = VersionUpdateThread(self)
            self.update_thread.start()
            return True
        except Exception as e:
            logger.error(
                _("downloader.log.error.async_update_failed").format(error=str(e))
            )
            return False

    def _publish_versions(self, payload):
        """保存并广播一次同步结果（结果可供迟到的订阅者补发）。"""
        with self._versions_lock:
            self._last_update_payload = payload
        try:
            self.versions_updated.emit(payload)
        except Exception as e:
            logger.error(f"发送版本清单更新信号失败: {str(e)}")

    def replay_last_update(self):
        """返回最后一次同步结果的副本，供 UI 在 connect 之后补发。

        构造 JDKDownloader 时后台线程就已经启动；若网络瞬时失败，线程可能
        在 DownloadTab 连接信号前就完成，emit 会无人接收。UI 连接后调用一次
        本方法即可补齐，避免界面永远停在「正在检查最新版本」。
        """
        with self._versions_lock:
            payload = self._last_update_payload
            return dict(payload) if payload else None

    def __del__(self):
        """析构函数"""
        try:
            # 有限等待：网络超时后线程会自行结束，退出程序时不能无限阻塞
            if self.update_thread and self.update_thread.isRunning():
                self.update_thread.requestInterruption()
                self.update_thread.wait(6000)
        except Exception as e:
            logger.error(
                _("downloader.log.error.cleanup_thread_failed").format(error=str(e))
            )

    def _fetch_upstream_releases(self):
        """获取上游完整版本清单（版本列表的唯一在线数据源）。

        available_releases 覆盖全部已发布 feature 版本，
        available_lts_releases 给出 LTS 标记。以后 JDK 发新版无需改代码。
        """
        try:
            response = requests.get(
                "https://api.adoptium.net/v3/info/available_releases", timeout=self.API_TIMEOUT
            )
            if response.status_code != 200:
                logger.warning(f"上游版本清单返回 HTTP {response.status_code}")
                return None
            data = response.json()
            if not isinstance(data, dict):
                logger.warning(f"上游版本清单格式异常: {type(data).__name__}")
                return None
            releases = data.get("available_releases")
            if not isinstance(releases, list) or not releases:
                return None
            lts = data.get("available_lts_releases") or []
            return {
                "available_releases": [str(v) for v in releases],
                "available_lts_releases": [str(v) for v in lts],
            }
        except Exception as e:
            logger.warning(f"获取上游版本清单失败: {str(e)}")
            return None

    def _apply_upstream_releases(self, upstream):
        """把上游清单应用到各发行版，并整体替换（不原地修改）。"""
        all_versions = sorted(
            {v for v in upstream["available_releases"] if v.isdigit()},
            key=int,
            reverse=True,
        )
        lts = {v for v in upstream["available_lts_releases"] if v.isdigit()}
        if not lts:
            lts = {v for v in all_versions if self._is_lts_by_rule(int(v))}

        # 这两家只发行 LTS 版本，按 LTS 过滤以免列出上游有而厂商没有的版本
        lts_only = ("Microsoft OpenJDK", "Amazon Corretto")
        result = {}
        with self._versions_lock:
            for vendor, cfg in self.api_config.items():
                versions = [v for v in all_versions if v in lts] if vendor in lts_only else list(all_versions)
                # 保留内置清单里的历史版本（上游不收录 9/10/12~15 等）
                for old in self.base_versions[vendor]:
                    if old not in versions:
                        versions.append(old)
                versions.sort(key=int, reverse=True)
                cfg["versions"] = versions
                result[vendor] = list(versions)
            self.lts_versions = set(lts)
            self.released_versions = set(all_versions) | {
                v for versions in result.values() for v in versions
            }
            self.version_source = "api"

        logger.info(
            f"上游版本清单已同步：{len(all_versions)} 个版本，LTS = {sorted(lts, key=int)}"
        )
        return {
            "source": "api",
            "versions": result,
            "lts": sorted(lts, key=int),
        }

    def _mark_offline(self):
        """上游不可用时保留当前清单并标记离线，不让界面悄悄退回旧数据。"""
        with self._versions_lock:
            result = {
                vendor: list(cfg["versions"])
                for vendor, cfg in self.api_config.items()
            }
            self.version_source = "builtin"
        logger.warning("上游版本清单不可用，界面将标注为离线版本列表")
        return {
            "source": "builtin",
            "versions": result,
            "lts": sorted(self.lts_versions, key=int),
        }

    @staticmethod
    def _is_lts_by_rule(major):
        """OpenJDK LTS 规律：8/11/17，之后从 21 起每 4 个版本一个 LTS。"""
        return major in (8, 11, 17) or (major >= 21 and (major - 21) % 4 == 0)

    def is_lts(self, version):
        """判断主版本号是否为 LTS（在线时以上游返回的 LTS 列表为准）。"""
        try:
            major = str(version).split(".")[0]
            with self._versions_lock:
                return major in self.lts_versions
        except Exception:
            return False

    def is_released(self, version):
        """该版本是否已正式发布（用于跳过 EA 页面探测）。"""
        try:
            major = str(version).split(".")[0]
            with self._versions_lock:
                return major in self.released_versions
        except Exception:
            return False

    def get_version_source(self):
        """返回当前版本清单来源：api 或 builtin。"""
        return self.version_source

    def get_version_status(self):
        """返回界面要显示的清单状态：checking / live / offline

        切换发行商时会重绘列表，如果此时一律写 "checking"，同步其实早已
        结束的界面会一直停在「正在检查最新版本」。
        """
        with self._versions_lock:
            payload = self._last_update_payload
            if payload is None:
                return "checking"
            return "live" if payload.get("source") == "api" else "offline"

    def refresh_versions_from_upstream(self):
        """手动刷新：重新拉取上游清单，完成后发 versions_updated 信号。

        返回是否启动了新线程；若上一次同步尚未结束则返回 False，调用方
        应等待那次同步的结果信号，不要重复禁用刷新按钮。
        """
        return self._async_update_versions()

    def _get_adoptium_os_name(self):
        """Adoptium API 的 os 枚举。

        注意与下载文件名里的标识不同：文件名用 ``macos``，而
        /v3/assets/latest 的 os 参数只接受 ``mac``，传 macos 会返回 404，
        导致 macOS 上所有新版本都解析不到下载链接。
        """
        if self._runtime_os == "Windows":
            return "windows"
        if self._runtime_os == "Darwin":
            return "mac"
        return "linux"

    def get_available_versions(self, vendor):
        """获取指定发行版可用的 JDK 版本列表（返回副本，避免外部修改内部状态）。"""
        try:
            logger.debug(
                _("downloader.log.debug.fetching_versions").format(vendor=vendor)
            )
            with self._versions_lock:
                versions = self.api_config.get(vendor, {}).get("versions")
                if versions:
                    return list(versions)
            return list(self.base_versions.get(vendor, []))
        except Exception as e:
            logger.error(_("downloader.log.error.fetch_failed").format(error=str(e)))
            return list(self.base_versions.get(vendor, []))

    def get_version_info(self, vendor, version):
        """获取版本详细信息"""
        try:
            logger.debug(
                _("downloader.log.debug.getting_info").format(
                    vendor=vendor, version=version
                )
            )
            # 在缓存键中加入当前语言
            current_lang = i18n_manager.current_lang
            cache_key = f"{vendor}-{version}-{current_lang}"

            if cache_key in self.version_info_cache:
                return self.version_info_cache[cache_key]

            info = self._fetch_version_info(vendor, version)
            if info:
                self.version_info_cache[cache_key] = info
                return info
            raise Exception(_("downloader.error.no_version_info"))
        except Exception as e:
            logger.error(_("downloader.log.error.info_failed").format(error=str(e)))
            return None

    def _fetch_version_info(self, vendor, version):
        """获取版本详细信息"""
        try:
            # 获取平台信息
            from .platform_manager import platform_manager

            is_windows = platform_manager.is_windows
            is_macos = platform_manager.is_macos
            arch = platform_manager.get_arch()

            # 如果是 Windows，使用 zip，否则使用 tar.gz
            ext = "zip" if is_windows else "tar.gz"

            # 基础版本特性映射
            version_features = {
                "23": {
                    "release_date": "2024-09-17",
                    "version_detail": "23",
                    "features": [
                        "version.feature.23.generics",
                        "version.feature.23.string_templates",
                        "version.feature.23.unnamed_patterns",
                        "version.feature.23.foreign_memory",
                        "version.feature.23.vector_api",
                    ],
                    "lts": False,
                },
                "22": {
                    "release_date": "2024-03-19",
                    "version_detail": "22",
                    "features": [
                        _("version.feature.22.scoped_values"),
                        _("version.feature.22.string_templates"),
                        _("version.feature.22.unnamed_patterns"),
                        _("version.feature.22.foreign_memory"),
                        _("version.feature.22.vector_api"),
                    ],
                    "lts": False,
                },
                "21": {
                    "release_date": "2023-09-19",
                    "version_detail": "21.0.2",
                    "features": [
                        _("version.feature.21.string_templates"),
                        _("version.feature.21.sequence_collections"),
                        _("version.feature.21.virtual_threads"),
                        _("version.feature.21.record_patterns"),
                        _("version.feature.21.zgc"),
                        _("version.feature.21.foreign_memory"),
                    ],
                    "lts": True,
                },
                "17": {
                    "release_date": "2021-09-14",
                    "version_detail": "17.0.10",
                    "features": [
                        _("version.feature.17.sealed_classes"),
                        _("version.feature.17.switch_patterns"),
                        _("version.feature.17.random_generator"),
                        _("version.feature.17.macos_aarch64"),
                        _("version.feature.17.macos_rendering"),
                    ],
                    "lts": True,
                },
                "11": {
                    "release_date": "2018-09-25",
                    "version_detail": "11.0.22",
                    "features": [
                        _("version.feature.11.http_client"),
                        _("version.feature.11.lambda_vars"),
                        _("version.feature.11.single_file"),
                        _("version.feature.11.unicode_10"),
                        _("version.feature.11.dynamic_constants"),
                        _("version.feature.11.epsilon_gc"),
                    ],
                    "lts": True,
                },
                "8": {
                    "release_date": "2014-03-18",
                    "version_detail": "8u402",
                    "features": [
                        _("version.feature.8.lambda"),
                        _("version.feature.8.method_ref"),
                        _("version.feature.8.default_methods"),
                        _("version.feature.8.stream_api"),
                        _("version.feature.8.date_time"),
                        _("version.feature.8.optional"),
                    ],
                    "lts": True,
                },
            }

            # 检查是否是 EA 版本
            is_ea = False
            is_temurin = False
            try:
                if vendor == "OpenJDK":
                    # 检查是否是 EA 版本
                    if version in version_features or self.is_released(version):
                        # 静态特性表或上游已发布清单中出现的都是正式版本
                        is_ea = False
                    else:
                        # 检查是否是 EA 版本
                        ea_url = f"https://jdk.java.net/{version}"
                        response = requests.get(ea_url, timeout=self.API_TIMEOUT)
                        if response.status_code == 200:
                            # 更精确的 EA 检测：检查当前版本的下载链接是否包含 ea 或 early_access
                            import re

                            download_links = re.findall(
                                r'https://download\.java\.net/java/[^"]+?openjdk-[^"]+?windows-x64_bin\.(?:zip|tar\.gz)',
                                response.text,
                            )
                            if download_links:
                                is_ea = any(
                                    "ea" in link.lower()
                                    or "early_access" in link.lower()
                                    for link in download_links
                                )
                            else:
                                # 如果找不到下载链接，检查页面内容
                                is_ea = (
                                    "early access" in response.text.lower()
                                    and f"jdk {version}" in response.text.lower()
                                )

                        # 如果不是 EA 版本，检查是否有正式发布版本
                        if not is_ea:
                            ga_url = "https://jdk.java.net/archive/"
                            response = requests.get(ga_url, timeout=self.API_TIMEOUT)
                            if response.status_code == 200:
                                # 检查是否存在该版本的 GA 发布
                                # 不能写死 windows-x64：macOS / Linux / ARM 上会永远匹配不到，
                                # 把已发布版本误判成需要 Temurin 回退。
                                pattern = (
                                    f'jdk{version}[^"]*?/GPL/openjdk-{version}[^"]*?'
                                    r'(?:windows|linux|macos)-(?:x64|aarch64|x86)_bin\.(?:zip|tar\.gz)'
                                )
                                if not re.search(pattern, response.text, re.I):
                                    # 如果既不是 EA 也找不到 GA 版本，尝试使用 Temurin
                                    temurin_url = f"https://api.adoptium.net/v3/assets/latest/{version}/hotspot"
                                    response = requests.get(temurin_url, timeout=self.API_TIMEOUT)
                                    if response.status_code == 200:
                                        is_temurin = True
            except:
                pass

            base_info = {
                "version": version,
                "version_detail": version_features.get(version, {}).get(
                    "version_detail", version
                ),
                "release_date": version_features.get(version, {}).get(
                    "release_date", _("version.info.unknown_release_date")
                ),
                "jvm_impl": "HotSpot",
                "arch": self._runtime_arch,
                "os": self._runtime_os,
                "features": [],
                "release_notes": "",
                "support_policy": "",
                "version_features": version_features.get(version, {}).get(
                    "features", ["version.info.generic_feature"]
                ),
                # LTS 以上游数据为准，不再依赖止于 23 的静态特性表
                "is_lts": self.is_lts(version),
                "is_ea": is_ea,
                "is_temurin": is_temurin,
            }

            try:
                if vendor == "Oracle JDK":
                    features = [
                        _("vendor.oracle.feature.commercial"),
                        _("vendor.oracle.feature.graalvm"),
                        _("vendor.oracle.feature.monitoring"),
                        _("vendor.oracle.feature.jfr"),
                        _("vendor.oracle.feature.jmc"),
                        _("vendor.oracle.feature.cds"),
                    ]

                    # 添加版本特定标记
                    if base_info["is_lts"]:
                        features.insert(0, _("vendor.oracle.feature.lts"))
                        base_info["support_policy"] = _("vendor.oracle.support.lts")
                        base_info["release_notes"] = _("vendor.oracle.notes.lts")
                    else:
                        features.insert(0, _("vendor.oracle.feature.sts"))
                        base_info["support_policy"] = _("vendor.oracle.support.sts")
                        base_info["release_notes"] = _("vendor.oracle.notes.sts")

                    # 添加许可提醒
                    features.append(_("vendor.oracle.feature.license"))

                    # 设置发行商特性
                    base_info["features"] = features
                    # 确保版本特性使用正确的国际化文本
                    if version in version_features:
                        base_info["version_features"] = [
                            _(feature)
                            for feature in version_features[version]["features"]
                        ]

                elif vendor == "OpenJDK":
                    features = [
                        _("vendor.openjdk.feature.reference"),
                        _("vendor.openjdk.feature.community"),
                        _("vendor.openjdk.feature.standard"),
                        _("vendor.openjdk.feature.updates"),
                        _("vendor.openjdk.feature.transparent"),
                    ]

                    # 添加版本特定标记
                    if is_ea:
                        features.insert(0, _("vendor.openjdk.feature.ea"))
                        base_info["support_policy"] = _("vendor.openjdk.support.ea")
                        base_info["release_notes"] = _("vendor.openjdk.notes.ea")
                    elif is_temurin:
                        features.insert(0, _("vendor.openjdk.feature.temurin"))
                        base_info["support_policy"] = _(
                            "vendor.openjdk.support.temurin"
                        )
                        base_info["release_notes"] = _("vendor.openjdk.notes.temurin")
                    elif not base_info["is_lts"]:
                        features.insert(0, _("vendor.openjdk.feature.sts"))
                        base_info["support_policy"] = _("vendor.openjdk.support.sts")
                        base_info["release_notes"] = _("vendor.openjdk.notes.sts")
                    else:
                        features.insert(0, _("vendor.openjdk.feature.lts"))
                        base_info["support_policy"] = _("vendor.openjdk.support.lts")
                        base_info["release_notes"] = _("vendor.openjdk.notes.lts")

                    base_info["features"] = features

                elif vendor == "Amazon Corretto":
                    features = [
                        _("vendor.corretto.feature.aws"),
                        _("vendor.corretto.feature.security"),
                        _("vendor.corretto.feature.performance"),
                        _("vendor.corretto.feature.production"),
                        _("vendor.corretto.feature.platform"),
                    ]

                    # 添加版本特定标记
                    if base_info["is_lts"]:
                        features.insert(0, _("vendor.corretto.feature.lts"))
                        base_info["support_policy"] = _("vendor.corretto.support.lts")
                        base_info["release_notes"] = _("vendor.corretto.notes.lts")
                    else:
                        features.insert(0, _("vendor.corretto.feature.sts"))
                        base_info["support_policy"] = _("vendor.corretto.support.sts")
                        base_info["release_notes"] = _("vendor.corretto.notes.sts")

                    base_info.update({"features": features})

                elif vendor == "Azul Zulu":
                    features = [
                        _("vendor.zulu.feature.tck"),
                        _("vendor.zulu.feature.performance"),
                        _("vendor.zulu.feature.custom"),
                        _("vendor.zulu.feature.cloud"),
                        _("vendor.zulu.feature.container"),
                    ]

                    # 添加版本特定标记
                    if base_info["is_lts"]:
                        features.insert(0, _("vendor.zulu.feature.lts"))
                        base_info["support_policy"] = _("vendor.zulu.support.lts")
                        base_info["release_notes"] = _("vendor.zulu.notes.lts")
                    else:
                        features.insert(0, _("vendor.zulu.feature.sts"))
                        base_info["support_policy"] = _("vendor.zulu.support.sts")
                        base_info["release_notes"] = _("vendor.zulu.notes.sts")

                    base_info.update({"features": features})

                elif vendor == "Microsoft OpenJDK":
                    features = [
                        _("vendor.microsoft.feature.performance"),
                        _("vendor.microsoft.feature.security"),
                        _("vendor.microsoft.feature.cloud"),
                        _("vendor.microsoft.feature.support"),
                        _("vendor.microsoft.feature.container"),
                    ]

                    # 添加版本特定标记
                    if base_info["is_lts"]:
                        features.insert(0, _("vendor.microsoft.feature.lts"))
                        base_info["support_policy"] = _("vendor.microsoft.support.lts")
                        base_info["release_notes"] = _("vendor.microsoft.notes.lts")
                    else:
                        features.insert(0, _("vendor.microsoft.feature.sts"))
                        base_info["support_policy"] = _("vendor.microsoft.support.sts")
                        base_info["release_notes"] = _("vendor.microsoft.notes.sts")

                    # 设置发行商特性
                    base_info["features"] = features
                    # 确保版本特性使用正确的国际化文本
                    if version in version_features:
                        base_info["version_features"] = [
                            _(feature)
                            for feature in version_features[version]["features"]
                        ]

                # 获取下载链接。这里只做展示，不探测可用性：探测要走 3~4 个
                # 网络请求（实测 OpenJDK 17.0.9 要 7.6 秒），而本方法在 UI
                # 线程被调用，版本一换界面就会僵住。真正的下载链接由下载线程
                # 调用 _get_download_url() 逐个验证。
                download_link = self._get_download_link(vendor, version, verify=False)

                # 预先获取所有需要的翻译文本
                translations = {
                    "title": _("version.info.detail.title"),
                    "release_date": _("jdk.info.release_date"),
                    "runtime": _("version.info.detail.runtime"),
                    "features": _("jdk.info.features"),
                    "version_features": _("jdk.info.version_features"),
                    "support_policy": _("jdk.info.support_policy"),
                    "download_link": _("version.info.download_link"),
                    "badge": {
                        "lts": _("version.badge.lts"),
                        "sts": _("version.badge.sts"),
                        "ea": _("version.badge.ea"),
                        "temurin": _("version.badge.temurin"),
                    },
                    "warning": {
                        "ea": _("version.warning.ea"),
                        "sts": _("version.warning.sts"),
                    },
                }

                # 确保所有特性文本都被翻译
                base_info["features"] = [
                    _(feature) if isinstance(feature, str) else feature
                    for feature in base_info["features"]
                ]
                base_info["version_features"] = [
                    _(feature) if isinstance(feature, str) else feature
                    for feature in base_info["version_features"]
                ]
                base_info["support_policy"] = (
                    _(base_info["support_policy"])
                    if isinstance(base_info["support_policy"], str)
                    else base_info["support_policy"]
                )
                base_info["release_notes"] = (
                    _(base_info["release_notes"])
                    if isinstance(base_info["release_notes"], str)
                    else base_info["release_notes"]
                )

                # 构建格式化的版本信息
                info_text = f"""<style>
                    .title {{ 
                        color: #1a73e8; 
                        font-weight: bold; 
                        font-size: 14px; 
                        margin-bottom: 10px;
                        display: flex;
                        align-items: center;
                        justify-content: space-between;
                    }}
                    .version-info {{
                        display: flex;
                        align-items: center;
                    }}
                    .vendor {{
                        color: #666666;
                        font-size: 12px;
                        font-weight: normal;
                        margin-left: 10px;
                        padding-left: 10px;
                        border-left: 2px solid #E0E0E0;
                    }}
                    .section {{ margin: 8px 0; }}
                    .label {{ color: #666666; font-weight: bold; }}
                    .value {{ color: #2C3E50; }}
                    .feature {{ color: #2C3E50; margin: 3px 0; }}
                    .note {{ color: #666666; font-style: italic; margin-top: 8px; }}
                    .badge {{ 
                        display: inline-block;
                        padding: 2px 8px;
                        border-radius: 4px;
                        font-size: 12px;
                        margin-left: 8px;
                        background-color: {'#1a73e8' if base_info['is_lts'] else '#34A853'};
                        color: white;
                    }}
                    .warning-badge {{
                        display: inline-block;
                        padding: 2px 8px;
                        border-radius: 4px;
                        font-size: 12px;
                        margin-left: 8px;
                        background-color: {'#EA4335' if base_info['is_ea'] else '#FBBC05'};
                        color: white;
                    }}
                    .provider-badge {{
                        display: inline-block;
                        padding: 2px 8px;
                        border-radius: 4px;
                        font-size: 12px;
                        margin-left: 8px;
                        background-color: #4285F4;
                        color: white;
                    }}
                    .version-feature {{
                        color: #1a73e8;
                        margin: 3px 0;
                        padding-left: 20px;
                        position: relative;
                    }}
                    .version-feature::before {{
                        content: "•";
                        position: absolute;
                        left: 8px;
                        color: #1a73e8;
                    }}
                    .divider {{
                        border-top: 1px solid #E0E0E0;
                        margin: 12px 0;
                    }}
                    .download-link {{
                        color: #1a73e8;
                        text-decoration: none;
                        margin-top: 10px;
                        display: block;
                    }}
                    .download-link:hover {{
                        text-decoration: underline;
                    }}
                    .warning-text {{
                        color: #EA4335;
                        font-weight: bold;
                        margin: 8px 0;
                    }}
                </style>
                <div class='title'>
                    <div class='version-info'>
                        {translations['title']} {base_info['version']} ({base_info['version_detail']})
                        <span class='vendor'>{vendor}</span>
                        <span class='badge'>{translations['badge']['lts'] if base_info['is_lts'] else translations['badge']['sts']}</span>
                        {f'<span class="warning-badge">{translations["badge"]["ea"]}</span>' if base_info['is_ea'] else ''}
                        {f'<span class="provider-badge">{translations["badge"]["temurin"]}</span>' if base_info['is_temurin'] else ''}
                    </div>
                </div>
                
                {f'<div class="warning-text">{translations["warning"]["ea"]}</div>' if base_info['is_ea'] else ''}
                {f'<div class="warning-text">{translations["warning"]["sts"]}</div>' if not base_info['is_lts'] and not base_info['is_ea'] else ''}
                
                <div class='section'>
                    <span class='label'>{translations['release_date']}:</span>
                    <span class='value'> {base_info['release_date']}</span>
                </div>
                
                <div class='section'>
                    <span class='label'>{translations['runtime']}:</span>
                    <span class='value'> {base_info['jvm_impl']} VM, {base_info['arch']}, {base_info['os']}</span>
                </div>
                
                <div class='section'>
                    <div class='label'>{translations['features']}:</div>
                    {"".join(f"<div class='feature'>{feature}</div>" for feature in base_info['features'])}
                </div>
                
                <div class='divider'></div>
                
                <div class='section'>
                    <div class='label'>{translations['version_features']}:</div>
                    {"".join(f"<div class='version-feature'>{feature}</div>" for feature in base_info['version_features'])}
                </div>
                
                <div class='divider'></div>
                
                <div class='section'>
                    <span class='label'>{translations['support_policy']}:</span>
                    <span class='value'> {base_info['support_policy']}</span>
                </div>
                
                <div class='note'>{base_info['release_notes']}</div>
                
                {f'<a href="{download_link}" class="download-link" target="_blank">{translations["download_link"]}</a>' if download_link else ''}"""

                return info_text
            except Exception as e:
                logger.error(_("version.info.detail.get_failed").format(error=str(e)))
                return _("version.info.not_available")

        except Exception as e:
            logger.error(_("downloader.log.error.info_failed").format(error=str(e)))
            return None

    @staticmethod
    def _probe_url(url, timeout=15):
        """确认链接确实可下载：只取首字节，不为了探测把整个包拉下来

        超时给得比普通请求宽松：探测的文件动辄上百 MB，CDN 冷启动加上
        慢网络，8 秒会误判成「链接失效」，用户就看不到这个发行商了。
        """
        try:
            response = requests.get(
                url,
                timeout=timeout,
                stream=True,
                allow_redirects=True,
                headers={"Range": "bytes=0-0"},
            )
            status = response.status_code
            response.close()
            return status in (200, 206)
        except Exception:
            return False

    def _resolve_openjdk_archive(self, version, os_name, arch, ext):
        """按主版本从 jdk.java.net 归档页解析最新的 GA 构建链接"""
        try:
            response = requests.get("https://jdk.java.net/archive/", timeout=15)
            if response.status_code != 200:
                return None
            pattern = re.compile(
                rf"https://download\.java\.net/java/GA/jdk{re.escape(version)}"
                rf"(?:\.\d+)*/[^\"']*?/GPL/openjdk-{re.escape(version)}"
                rf"(?P<patch>(?:\.\d+)*)_{re.escape(os_name)}-{re.escape(arch)}"
                rf"_bin\.{re.escape(ext)}"
            )
            best = None
            for match in pattern.finditer(response.text):
                key = tuple(
                    int(part) for part in match.group("patch").split(".") if part.isdigit()
                )
                if best is None or key > best[0]:
                    best = (key, match.group(0))
            if best:
                logger.debug(f"OpenJDK {version} 归档解析到 {best[1]}")
                return best[1]
        except Exception as e:
            logger.warning(f"解析 OpenJDK {version} 归档链接失败: {str(e)}")
        return None

    def _resolve_openjdk_ea(self, version, os_name, arch, ext):
        """从 jdk.java.net/{version} 页面取链接

        当前 GA 版本页面给的是 GA 目录，尚未 GA 的给 early_access 目录，
        两种都要认。
        """
        try:
            response = requests.get(f"https://jdk.java.net/{version}", timeout=8)
            if response.status_code != 200:
                return None
            pattern = re.compile(
                rf"https://download\.java\.net/java/(?:early_access|GA)/jdk{re.escape(version)}"
                rf"/[^\"']*?/GPL/openjdk-{re.escape(version)}[^\"']*?"
                rf"_{re.escape(os_name)}-{re.escape(arch)}_bin\.{re.escape(ext)}"
            )
            match = pattern.search(response.text)
            if match:
                return match.group(0)
        except Exception as e:
            logger.warning(f"解析 OpenJDK {version} EA 链接失败: {str(e)}")
        return None

    def _get_download_link(self, vendor, version, verify=True, cancel_check=None):
        """获取官方下载链接

        verify=False 用于「版本信息面板」这类只需要展示一个链接的场景：
        逐个探测候选地址要发 3~4 个请求，实测 OpenJDK 17.0.9 需要 7.6 秒，
        而 _fetch_version_info 是在 UI 线程被调用的，会把界面卡住。真正下载
        走的是默认的 verify=True，仍旧保证拿到的链接可用。

        cancel_check 是下载线程传进来的取消判断。解析链接要串行发好几个
        请求，不在这里响应取消的话，用户点了「取消」要等十几秒才有反应。
        """
        def cancelled():
            return bool(cancel_check and cancel_check())

        try:
            # 获取当前平台信息
            from .platform_manager import platform_manager

            is_windows = platform_manager.is_windows
            is_macos = platform_manager.is_macos
            is_linux = platform_manager.is_linux
            arch = platform_manager.get_arch()  # 获取系统架构

            # 根据平台选择文件扩展名和系统标识
            if is_windows:
                ext = "zip"
                os_name = "windows"
            elif is_macos:
                ext = "tar.gz"
                os_name = "macos"
            else:  # Linux
                ext = "tar.gz"
                os_name = "linux"

            if vendor == "Oracle JDK":
                return "https://www.oracle.com/java/technologies/downloads/"

            elif vendor == "OpenJDK":
                # OpenJDK 官方下载链接
                version_map = {
                    "23": f"https://download.java.net/java/early_access/jdk23/36/GPL/openjdk-23-ea+36_{os_name}-{arch}_bin.{ext}",
                    "22": f"https://download.java.net/java/GA/jdk22/830ec9fcccef480bb3e73fb7ecafe059/36/GPL/openjdk-22_{os_name}-{arch}_bin.{ext}",
                    "21": f"https://download.java.net/java/GA/jdk21.0.2/f2283984656d49d69e91c558476027ac/13/GPL/openjdk-21.0.2_{os_name}-{arch}_bin.{ext}",
                    "20": f"https://download.java.net/java/GA/jdk20.0.2/6e380f22cbe7469fa75fb448bd903d8e/9/GPL/openjdk-20.0.2_{os_name}-{arch}_bin.{ext}",
                    "19": f"https://download.java.net/java/GA/jdk19.0.2/fdb695a9d9064ad6b064dc6df578380c/7/GPL/openjdk-19.0.2_{os_name}-{arch}_bin.{ext}",
                    "18": f"https://download.java.net/java/GA/jdk18.0.2.1/db379da656dc47308e138f21b33976fa/1/GPL/openjdk-18.0.2.1_{os_name}-{arch}_bin.{ext}",
                    "17": f"https://download.java.net/java/GA/jdk17.0.10/f81d6d7e987c4195b39a77500ee79993/7/GPL/openjdk-17.0.10_{os_name}-{arch}_bin.{ext}",
                    "16": f"https://download.java.net/java/GA/jdk16.0.2/d4a915d82b4c4fbb9bde534da945d746/7/GPL/openjdk-16.0.2_{os_name}-{arch}_bin.{ext}",
                    "15": f"https://download.java.net/java/GA/jdk15.0.2/0d1cfde4252546c6931946de8db48ee2/7/GPL/openjdk-15.0.2_{os_name}-{arch}_bin.{ext}",
                    "14": f"https://download.java.net/java/GA/jdk14.0.2/205943a0976c4ed48cb16f1043c5c647/12/GPL/openjdk-14.0.2_{os_name}-{arch}_bin.{ext}",
                    "13": f"https://download.java.net/java/GA/jdk13.0.2/d4173c853231432d94f001e99d882ca7/8/GPL/openjdk-13.0.2_{os_name}-{arch}_bin.{ext}",
                    "12": f"https://download.java.net/java/GA/jdk12.0.2/e482c34c86bd4bf8b56c0b35558996b9/10/GPL/openjdk-12.0.2_{os_name}-{arch}_bin.{ext}",
                    "11": f"https://download.java.net/java/GA/jdk11.0.22/d3fd698c6a1c4aa6ad1fca312585d76b/7/GPL/openjdk-11.0.22_{os_name}-{arch}_bin.{ext}",
                    "10": f"https://download.java.net/java/GA/jdk10/10.0.2/19aef61b38124481863b1413dce1855f/13/openjdk-10.0.2_{os_name}-{arch}_bin.{ext}",
                    "9": f"https://download.java.net/java/GA/jdk9/9.0.4/binaries/openjdk-9.0.4_{os_name}-{arch}_bin.{ext}",
                    "8": f"https://github.com/adoptium/temurin8-binaries/releases/download/jdk8u402-b06/OpenJDK8U-jdk_{arch}_{os_name}_hotspot_8u402b06.{ext}",
                }

                # 映射表是 2024 年的快照，补丁版本和目录 hash 会随发版变化
                # （jdk17.0.10 / jdk23 的目录已经 404）。先探测表内链接，
                # 失效时回退 Temurin：jdk.java.net 只托管当前 GA，17 页面已
                # 明确标注 superseded，archive 里也只到 17.0.2。
                candidate = version_map.get(version)
                if not verify:
                    # 展示用链接：不探测，直接给映射表里的地址
                    return candidate
                if cancelled():
                    return None
                if candidate and self._probe_url(candidate):
                    return candidate

                if cancelled():
                    return None
                fallback = self._get_temurin_download_url(version)
                if fallback:
                    logger.warning(
                        f"OpenJDK {version} 官方构建不可用，已回退到 Temurin"
                    )
                    return fallback

                if cancelled():
                    return None
                resolved = self._resolve_openjdk_archive(version, os_name, arch, ext)
                if resolved and self._probe_url(resolved):
                    return resolved

                if cancelled():
                    return None
                ea_link = self._resolve_openjdk_ea(version, os_name, arch, ext)
                if ea_link and self._probe_url(ea_link):
                    return ea_link

                if candidate:
                    logger.warning(f"OpenJDK {version} 没有可用的官方构建链接")
                return None

            elif vendor == "Eclipse Temurin (Adoptium)":
                # 本地映射只作离线兜底：补丁版本号会过期，且 macOS 的文件
                # 名段是 mac（平台标识是 macos），照搬平台标识会拼出 404。
                temurin_os = "mac" if is_macos else os_name
                version_map = {
                    "23": f"https://github.com/adoptium/temurin23-binaries/releases/download/jdk-23-ea+36/OpenJDK23U-jdk_{arch}_{temurin_os}_hotspot_ea_23-0-36.{ext}",
                    "22": f"https://github.com/adoptium/temurin22-binaries/releases/download/jdk-22%2B36/OpenJDK22U-jdk_{arch}_{temurin_os}_hotspot_22_36.{ext}",
                    "21": f"https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.2%2B13/OpenJDK21U-jdk_{arch}_{temurin_os}_hotspot_21.0.2_13.{ext}",
                    "20": f"https://github.com/adoptium/temurin20-binaries/releases/download/jdk-20.0.2%2B9/OpenJDK20U-jdk_{arch}_{temurin_os}_hotspot_20.0.2_9.{ext}",
                    "19": f"https://github.com/adoptium/temurin19-binaries/releases/download/jdk-19.0.2%2B7/OpenJDK19U-jdk_{arch}_{temurin_os}_hotspot_19.0.2_7.{ext}",
                    "18": f"https://github.com/adoptium/temurin18-binaries/releases/download/jdk-18.0.2.1%2B1/OpenJDK18U-jdk_{arch}_{temurin_os}_hotspot_18.0.2.1_1.{ext}",
                    "17": f"https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.10%2B7/OpenJDK17U-jdk_{arch}_{temurin_os}_hotspot_17.0.10_7.{ext}",
                    "16": f"https://github.com/adoptium/temurin16-binaries/releases/download/jdk-16.0.2%2B7/OpenJDK16U-jdk_{arch}_{temurin_os}_hotspot_16.0.2_7.{ext}",
                    "15": f"https://github.com/adoptium/temurin15-binaries/releases/download/jdk-15.0.2%2B7/OpenJDK15U-jdk_{arch}_{temurin_os}_hotspot_15.0.2_7.{ext}",
                    "14": f"https://github.com/adoptium/temurin14-binaries/releases/download/jdk-14.0.2%2B12/OpenJDK14U-jdk_{arch}_{temurin_os}_hotspot_14.0.2_12.{ext}",
                    "13": f"https://github.com/adoptium/temurin13-binaries/releases/download/jdk-13.0.2%2B8/OpenJDK13U-jdk_{arch}_{temurin_os}_hotspot_13.0.2_8.{ext}",
                    "12": f"https://github.com/adoptium/temurin12-binaries/releases/download/jdk-12.0.2%2B10/OpenJDK12U-jdk_{arch}_{temurin_os}_hotspot_12.0.2_10.{ext}",
                    "11": f"https://github.com/adoptium/temurin11-binaries/releases/download/jdk-11.0.22%2B7/OpenJDK11U-jdk_{arch}_{temurin_os}_hotspot_11.0.22_7.{ext}",
                    "10": f"https://github.com/adoptium/temurin10-binaries/releases/download/jdk-10.0.2%2B13.1/OpenJDK10U-jdk_{arch}_{temurin_os}_hotspot_10.0.2_13.{ext}",
                    "9": f"https://github.com/adoptium/temurin9-binaries/releases/download/jdk-9.0.4%2B11/OpenJDK9U-jdk_{arch}_{temurin_os}_hotspot_9.0.4_11.{ext}",
                    "8": f"https://github.com/adoptium/temurin8-binaries/releases/download/jdk8u402-b06/OpenJDK8U-jdk_{arch}_{temurin_os}_hotspot_8u402b06.{ext}",
                }

                # 优先按版本号从 Adoptium API 解析，始终拿到当前最新补丁
                if not verify:
                    # 展示用链接：API 查询要 2 秒以上，这里直接用本地映射
                    return version_map.get(version)

                api_link = self._get_temurin_download_url(version)
                if api_link:
                    return api_link

                logger.warning(f"Adoptium API 未返回 JDK {version}，改用本地映射")
                # 映射表以主版本号为键，调用方传的往往是 17.0.9
                return version_map.get(version) or version_map.get(
                    self._major_version(version)
                )

            elif vendor == "Microsoft OpenJDK":
                # Microsoft OpenJDK 下载链接
                if is_windows:
                    os_suffix = "windows"
                elif is_macos:
                    os_suffix = "macos"
                else:
                    os_suffix = "linux"

                # Microsoft OpenJDK 版本映射
                version_map = {
                    "21": f"https://aka.ms/download-jdk/microsoft-jdk-21.0.2-{os_suffix}-{arch}.{ext}",
                    "17": f"https://aka.ms/download-jdk/microsoft-jdk-17.0.10-{os_suffix}-{arch}.{ext}",
                    "11": f"https://aka.ms/download-jdk/microsoft-jdk-11.0.22-{os_suffix}-{arch}.{ext}",
                    "8": f"https://aka.ms/download-jdk/microsoft-jdk-8.0.402-{os_suffix}-{arch}.{ext}",
                }

                # 如果版本不在映射表中，尝试从 API 获取
                major = self._major_version(version)
                if version not in version_map:
                    try:
                        # latest 别名同样只认主版本号
                        api_url = f"https://aka.ms/download-jdk/microsoft-jdk-{major}-latest-{os_suffix}-{arch}.{ext}"
                        response = requests.head(api_url, timeout=self.API_TIMEOUT)
                        if response.status_code == 200:
                            return api_url
                    except Exception as e:
                        logger.error(
                            f"获取 Microsoft OpenJDK {version} 下载链接失败: {str(e)}"
                        )

                # 映射表以主版本号为键，调用方传的往往是 17.0.9
                return version_map.get(version) or version_map.get(major)

            elif vendor == "Amazon Corretto":
                # Amazon Corretto 下载链接
                if is_windows:
                    os_suffix = "windows"
                elif is_macos:
                    os_suffix = "macos"
                else:
                    os_suffix = "linux"

                # latest 别名只认主版本号：带上补丁号（amazon-corretto-17.0.9-…）
                # 直接返回 404。用主版本号探一次 302，重定向目标里带着精确版本，
                # 拼成 resources 地址后既精确又长期有效。
                major = str(version).split(".")[0]
                alias = (
                    f"https://corretto.aws/downloads/latest/"
                    f"amazon-corretto-{major}-{arch}-{os_suffix}-jdk.{ext}"
                )
                try:
                    response = requests.get(
                        alias, allow_redirects=False, timeout=self.API_TIMEOUT
                    )
                    if response.status_code in (301, 302):
                        location = response.headers.get("Location", "")
                        if location:
                            return urljoin("https://corretto.aws", location)
                    if response.status_code == 200:
                        return alias
                except Exception as e:
                    logger.error(f"获取 Corretto {version} 下载链接失败: {str(e)}")
                return alias

            elif vendor == "Azul Zulu":
                # Azul Zulu 下载链接
                if is_windows:
                    os_suffix = "win"
                elif is_macos:
                    os_suffix = "macosx"
                else:
                    os_suffix = "linux"

                # 尝试获取最新版本信息
                try:
                    api_url = "https://api.azul.com/zulu/download/community/v1.0/bundles/latest/"
                    params = {
                        "jdk_version": version,
                        "os": os_suffix,
                        "arch": arch,
                        "ext": ext,
                        "bundle_type": "jdk",
                    }
                    response = requests.get(api_url, params=params, timeout=self.API_TIMEOUT)
                    if response.status_code == 200:
                        data = response.json()
                        if data and "url" in data:
                            return data["url"]
                except Exception as e:
                    logger.error(f"获取 Zulu {version} 下载链接失败: {str(e)}")

                # 如果API调用失败，使用预定义的版本映射
                version_map = {
                    "21": f"https://cdn.azul.com/zulu/bin/zulu21.32.17-ca-jdk21.0.2-{os_suffix}_{arch}.{ext}",
                    "17": f"https://cdn.azul.com/zulu/bin/zulu17.48.15-ca-jdk17.0.10-{os_suffix}_{arch}.{ext}",
                    "11": f"https://cdn.azul.com/zulu/bin/zulu11.70.15-ca-jdk11.0.22-{os_suffix}_{arch}.{ext}",
                    "8": f"https://cdn.azul.com/zulu/bin/zulu8.76.0.17-ca-jdk8.0.402-{os_suffix}_{arch}.{ext}",
                }
                return version_map.get(version)

            # 如果没有找到下载链接，返回 None
            return None

        except Exception as e:
            logger.error(f"获取下载链接失败: {str(e)}")
            return None

    def _get_download_url(self, vendor: str, version: str, cancel_check=None) -> Optional[str]:
        """获取下载链接（兼容性方法）

        Args:
            vendor: JDK 发行商
            version: JDK 版本
            cancel_check: 可选回调，返回 True 表示调用方已取消

        Returns:
            下载链接
        """
        try:
            # 获取平台信息
            from .platform_manager import platform_manager

            is_windows = platform_manager.is_windows
            is_macos = platform_manager.is_macos
            arch = platform_manager.get_arch()

            # 根据平台选择系统标识
            if is_windows:
                os_name = "windows"
            elif is_macos:
                os_name = "macos"
            else:  # Linux
                os_name = "linux"

            # 镜像表用的是内部短名（adoptium/microsoft/...），调用方传的是
            # 显示名（Eclipse Temurin (Adoptium)），get_download_url 从未命中
            # 过；与其保留一段永远返回空串的「加速」逻辑，不如直接走已经
            # 逐个验证过的官方/上游解析。
            cache_key = (vendor, version)
            if cache_key in self._link_cache:
                return self._link_cache[cache_key]

            url = self._get_download_link(vendor, version, cancel_check=cancel_check)
            if url:
                self._link_cache[cache_key] = url
                return url

            if cancel_check and cancel_check():
                return None

            # 新发布的版本往往还没有厂商专属映射表；按版本号从上游 API 动态解析，
            # 避免「列表里能选、点了却没有下载链接」（沿用 OpenJDK 分支既有的 Temurin 回退策略）
            if self.is_released(version):
                fallback = self._get_temurin_download_url(version)
                if fallback:
                    logger.warning(
                        f"{vendor} JDK {version} 暂无专属下载链接，已回退到 Temurin 官方构建"
                    )
                    self._link_cache[cache_key] = fallback
                    return fallback
            return None

        except Exception as e:
            logger.error(f"获取下载链接失败: {str(e)}")
            return None

    @staticmethod
    def _major_version(version):
        """取主版本号：17.0.9 / 17+9 / 17 -> 17；解析不出时原样返回

        映射表和上游 API 都以主版本号为键，而调用方传的是 17.0.9 这种完整
        版本号，不做归一化就永远查不到。
        """
        match = re.match(r"(\d+)", str(version))
        return match.group(1) if match else str(version)

    def _get_temurin_download_url(self, version):
        """按版本号从 Adoptium API 动态解析下载链接，新增版本无需维护映射表。

        assets/latest 只接受主版本号（17）。传完整补丁号（17.0.9）会直接
        404——「查不到就走 Temurin 回退」于是变成必然失败，用户只看到
        「找不到下载链接」。这里统一取主版本，拿该主版本的最新补丁。
        """
        match = re.match(r"(\d+)", str(version))
        if not match:
            return None
        major = match.group(1)
        try:
            api_os = self._get_adoptium_os_name()
            response = requests.get(
                f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot",
                params={
                    "architecture": self._runtime_arch,
                    "image_type": "jdk",
                    "os": api_os,
                    "vendor": "eclipse",
                    "page_size": 1,
                },
                timeout=self.API_TIMEOUT,
            )
            if response.status_code != 200:
                logger.warning(
                    f"上游未提供 JDK {version} 的 {api_os}/{self._runtime_arch} 构建：HTTP {response.status_code}"
                )
                return None
            data = response.json()
            if isinstance(data, list) and data:
                link = data[0].get("binary", {}).get("package", {}).get("link")
                return link or None
            logger.warning(
                f"上游未提供 JDK {version} 的 {api_os}/{self._runtime_arch} 构建包"
            )
        except Exception as e:
            logger.warning(f"动态解析 JDK {version} 下载链接失败: {str(e)}")
        return None

    def download(
        self,
        vendor: str,
        version: str,
        os_name: str,
        arch: str,
        save_path: str,
        progress_callback=None,
    ) -> Tuple[bool, str, Optional[Dict]]:
        """下载 JDK

        Args:
            vendor: JDK 发行商
            version: JDK 版本
            os_name: 操作系统
            arch: 架构
            save_path: 保存路径
            progress_callback: 进度回调函数

        Returns:
            (是否成功, 消息, JDK信息字典)
        """
        response = None
        try:
            # 确保保存路径是绝对路径
            save_path = os.path.abspath(save_path)
            save_dir = os.path.dirname(save_path)

            # 确保目录存在，如果不存在则创建
            try:
                if not os.path.exists(save_dir):
                    os.makedirs(save_dir, exist_ok=True)
                elif not os.path.isdir(save_dir):
                    return (
                        False,
                        _("downloader.error.path_not_dir").format(path=save_dir),
                        None,
                    )
                elif not os.access(save_dir, os.W_OK):
                    return (
                        False,
                        _("downloader.error.path_not_writable").format(path=save_dir),
                        None,
                    )
            except Exception as e:
                return (
                    False,
                    _("downloader.error.create_dir_failed").format(error=str(e)),
                    None,
                )

            # 如果文件已存在，先删除
            if os.path.exists(save_path):
                try:
                    os.remove(save_path)
                except Exception as e:
                    return (
                        False,
                        _("downloader.error.remove_existing_failed").format(
                            error=str(e)
                        ),
                        None,
                    )

            # 获取下载URL（优先使用镜像源）
            url = None
            if self.mirrors:
                url = self.mirrors.get_download_url(vendor, version, os_name, arch)

            # 如果没有找到镜像源，使用官方源
            if not url:
                url = self._get_download_link(vendor, version)

            if not url:
                # 根据不同供应商提供不同的手动下载指导
                if vendor == "Oracle JDK":
                    manual_url = "https://www.oracle.com/java/technologies/downloads/"
                    return (
                        False,
                        _("downloader.manual.oracle").format(
                            url=manual_url,
                            version=version,
                            dir=os.path.dirname(save_path),
                        ),
                        None,
                    )
                elif vendor == "OpenJDK":
                    manual_url = "https://jdk.java.net/"
                    return (
                        False,
                        _("downloader.manual.openjdk").format(
                            url=manual_url,
                            version=version,
                            dir=os.path.dirname(save_path),
                        ),
                        None,
                    )
                elif vendor == "Amazon Corretto":
                    manual_url = "https://aws.amazon.com/corretto/"
                    return (
                        False,
                        _("downloader.manual.corretto").format(
                            url=manual_url,
                            version=version,
                            dir=os.path.dirname(save_path),
                        ),
                        None,
                    )
                elif vendor == "Azul Zulu":
                    manual_url = "https://www.azul.com/downloads/"
                    return (
                        False,
                        _("downloader.manual.zulu").format(
                            url=manual_url,
                            version=version,
                            dir=os.path.dirname(save_path),
                        ),
                        None,
                    )
                else:
                    return (
                        False,
                        _("downloader.manual.other").format(
                            vendor=vendor, version=version
                        ),
                        None,
                    )

            # 创建保存目录
            os.makedirs(os.path.dirname(save_path), exist_ok=True)

            # 设置请求头
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
                "Cache-Control": "max-age=0",
            }

            # 先检查链接是否可用
            head_response = requests.head(url, headers=headers, timeout=10)
            if head_response.status_code == 403:
                # 特殊处理 403 错误（通常是需要登录）
                if vendor == "Oracle JDK":
                    manual_url = "https://www.oracle.com/java/technologies/downloads/"
                    return (
                        False,
                        _("downloader.error.oracle_auth").format(
                            url=manual_url,
                            version=version,
                            dir=os.path.dirname(save_path),
                        ),
                        None,
                    )
                return False, _("downloader.error.access_denied").format(url=url), None
            elif head_response.status_code != 200:
                return (
                    False,
                    _("downloader.error.invalid_url").format(
                        status=head_response.status_code, url=url
                    ),
                    None,
                )

            # 下载文件
            response = self.session.get(url, stream=True, headers=headers, timeout=30)
            if response.status_code != 200:
                return (
                    False,
                    _("downloader.error.download_failed").format(
                        status=response.status_code
                    ),
                    None,
                )

            total_size = int(response.headers.get("content-length", 0))
            if total_size == 0:
                return False, _("downloader.error.no_size").format(url=url), None

            block_size = 1024 * 1024  # 1 MB
            downloaded_size = 0
            last_progress_time = time.time()

            with open(save_path, "wb") as f:
                # 如果progress_callback有file_handle属性，设置它
                if hasattr(progress_callback, "set_handles"):
                    progress_callback.set_handles(response, f)

                for data in response.iter_content(block_size):
                    # 检查是否取消下载
                    if (
                        hasattr(progress_callback, "cancelled")
                        and progress_callback.cancelled
                    ):
                        f.close()
                        response.close()
                        if os.path.exists(save_path):
                            try:
                                os.remove(save_path)
                            except Exception as e:
                                logger.error(
                                    _("downloader.error.cleanup_failed").format(
                                        error=str(e)
                                    )
                                )
                        return False, _("downloader.status.cancelled"), None

                    downloaded_size += len(data)
                    f.write(data)

                    # 限制进度回调的频率，每0.1秒最多一次
                    current_time = time.time()
                    if progress_callback and (current_time - last_progress_time >= 0.1):
                        progress_callback(downloaded_size, total_size)
                        last_progress_time = current_time

            # 验证下载的文件大小
            if os.path.getsize(save_path) != total_size:
                if os.path.exists(save_path):
                    os.remove(save_path)
                return False, _("downloader.error.incomplete"), None

            # 获取版本信息
            version_info = self.get_version_info(vendor, version)

            # 获取完整版本号（如果有）
            full_version = version
            if version_info and "version_detail" in version_info:
                full_version = version_info["version_detail"]
            elif version_info and "full_version" in version_info:
                full_version = version_info["full_version"]

            # 生成发行商目录名
            vendor_dir_name = {
                "Oracle JDK": "oracle",
                "OpenJDK": "openjdk",
                "Eclipse Temurin (Adoptium)": "temurin",
                "Microsoft OpenJDK": "microsoft",
                "Amazon Corretto": "corretto",
                "Azul Zulu": "zulu",
            }.get(vendor, vendor.lower().replace(" ", "-"))

            # 生成JDK目录名（只包含版本号）
            jdk_dir_name = f"jdk-{full_version}"

            # 构建完整路径：vendor/jdk-version
            vendor_dir = os.path.join(os.path.dirname(save_path), vendor_dir_name)
            jdk_dir = os.path.join(vendor_dir, jdk_dir_name)

            # 确保发行商目录存在
            if not os.path.exists(vendor_dir):
                os.makedirs(vendor_dir, exist_ok=True)

            # 检查目录是否已存在
            if os.path.exists(jdk_dir):
                # 如果目录已存在，返回提示信息
                return (
                    False,
                    _("download.error.already_exists").format(
                        vendor=vendor,
                        version=full_version,
                        path=os.path.abspath(jdk_dir),
                    ),
                    None,
                )

            # 准备JDK信息，包含完整的版本和发行商信息
            jdk_info = {
                "path": os.path.abspath(jdk_dir),
                "version": version,
                "full_version": full_version,
                "type": "downloaded",
                "vendor": vendor,
                "arch": arch,
                "features": version_info.get("features", []) if version_info else [],
                "import_time": int(datetime.now().timestamp()),
                "display_name": f"{vendor} JDK {full_version} ({arch})",  # 添加显示名称
            }

            # 如果是 OpenJDK 且使用了 Temurin 构建
            if (
                vendor == "OpenJDK"
                and version_info
                and "is_temurin" in version_info
                and version_info["is_temurin"]
            ):
                jdk_info["vendor"] = "Eclipse Temurin"
                jdk_info["display_name"] = (
                    f"Eclipse Temurin JDK {full_version} ({arch})"
                )

            return True, _("downloader.status.success"), jdk_info

        except requests.Timeout:
            if os.path.exists(save_path):
                os.remove(save_path)
            return False, _("downloader.error.timeout").format(url=url), None

        except requests.ConnectionError:
            if os.path.exists(save_path):
                os.remove(save_path)
            return False, _("downloader.error.connection").format(url=url), None

        except Exception as e:
            if os.path.exists(save_path):
                os.remove(save_path)
            error_msg = str(e)
            logger.error(_("downloader.error.general").format(error=error_msg))
            return False, _("downloader.error.general").format(error=error_msg), None

        finally:
            if response:
                response.close()

    # 以下按厂商抓页面的旧实现已不再作为版本清单数据源：
    # 清单统一由 _fetch_upstream_releases() 从 Adoptium API 获取（见 VersionUpdateThread）。
    # 保留仅供兼容历史调用，调用结果不会自动刷新界面。

    def _get_oracle_versions(self):
        """获取Oracle JDK版本列表"""
        try:
            import requests

            response = requests.get(
                "https://www.oracle.com/java/technologies/downloads/", timeout=self.API_TIMEOUT
            )
            if response.status_code == 200:
                import re

                # 查找最新版本号
                latest_version = re.search(r"Java (\d+)", response.text)
                if latest_version:
                    latest = latest_version.group(1)
                    versions = self.base_versions["Oracle JDK"]
                    if latest not in versions:
                        versions.insert(0, latest)
                    return versions
        except Exception as e:
            logger.error(f"获取Oracle JDK版本列表失败: {str(e)}")
        return self.base_versions["Oracle JDK"]

    def _get_openjdk_versions(self):
        """获取OpenJDK版本列表"""
        try:
            import requests

            response = requests.get("https://jdk.java.net/", timeout=self.API_TIMEOUT)
            if response.status_code == 200:
                import re

                # 查找最新版本号
                latest_version = re.search(r"JDK (\d+)", response.text)
                if latest_version:
                    latest = latest_version.group(1)
                    versions = self.base_versions["OpenJDK"]
                    if latest not in versions:
                        versions.insert(0, latest)
                    return versions
        except Exception as e:
            logger.error(f"获取OpenJDK版本列表失败: {str(e)}")
        return self.base_versions["OpenJDK"]

    def _get_adoptium_versions(self):
        """获取Adoptium版本列表"""
        try:
            import requests

            response = requests.get(
                "https://api.adoptium.net/v3/info/available_releases", timeout=self.API_TIMEOUT
            )
            if response.status_code == 200:
                data = response.json()
                if "available_releases" in data:
                    latest = str(max(data["available_releases"]))
                    versions = self.base_versions["Eclipse Temurin (Adoptium)"]
                    if latest not in versions:
                        versions.insert(0, latest)
                    return versions
        except Exception as e:
            logger.error(
                _("downloader.log.error.fetch_adoptium_failed").format(error=str(e))
            )
        return self.base_versions["Eclipse Temurin (Adoptium)"]

    def _get_corretto_versions(self):
        """获取Amazon Corretto版本列表"""
        try:
            import requests

            # 使用 GitHub API 获取 Corretto 版本信息
            response = requests.get(
                "https://api.github.com/repos/corretto/corretto-jdk/releases",
                timeout=10,
                headers={"Accept": "application/vnd.github.v3+json"},
            )
            if response.status_code == 200:
                data = response.json()
                versions = set()
                for release in data:
                    # 从 tag_name 中提取版本号
                    if isinstance(release, dict) and "tag_name" in release:
                        import re

                        version_match = re.search(r"(\d+)\.", release["tag_name"])
                        if version_match:
                            major_version = version_match.group(1)
                            if major_version.isdigit():
                                versions.add(major_version)

                if versions:
                    # 转换为列表并按数字大小排序
                    versions = sorted(
                        list(versions), key=lambda x: int(x), reverse=True
                    )
                    # 更新基础版本列表
                    base_versions = self.base_versions["Amazon Corretto"]
                    # 添加新版本到列表开头
                    for version in versions:
                        if version not in base_versions:
                            base_versions.insert(0, version)
                    return base_versions
        except Exception as e:
            logger.error(f"获取Corretto版本列表失败: {str(e)}")
        return self.base_versions["Amazon Corretto"]

    def _get_zulu_versions(self):
        """获取Azul Zulu版本列表"""
        try:
            import requests

            response = requests.get(
                "https://api.azul.com/zulu/download/community/v1.0/bundles/available",
                timeout=self.API_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json()
                versions = set()
                for bundle in data:
                    if isinstance(bundle, dict) and "jdk_version" in bundle:
                        major_version = bundle["jdk_version"].split(".")[0]
                        try:
                            # 确保版本号是数字
                            if major_version.isdigit():
                                versions.add(major_version)
                        except:
                            continue

                if versions:
                    # 转换为列表并按数字大小排序
                    versions = sorted(
                        list(versions), key=lambda x: int(x), reverse=True
                    )
                    # 更新基础版本列表
                    base_versions = self.base_versions["Azul Zulu"]
                    # 添加新版本到列表开头
                    for version in versions:
                        if version not in base_versions:
                            base_versions.insert(0, version)
                    return base_versions
        except Exception as e:
            logger.error(
                _("downloader.log.error.fetch_zulu_failed").format(error=str(e))
            )
        return self.base_versions["Azul Zulu"]

    def get_versions(self, vendor: str) -> List[str]:
        """获取可用的 JDK 版本列表

        Args:
            vendor: JDK 发行商

        Returns:
            版本列表
        """
        try:
            # 检查 vendor 是否在 api_config 中
            if vendor not in self.api_config:
                logger.error(
                    _("downloader.error.unsupported_vendor").format(vendor=vendor)
                )
                return []

            # 返回已缓存的版本列表
            return self.api_config[vendor]["versions"]

        except Exception as e:
            logger.error(_("downloader.error.fetch_failed").format(error=str(e)))
            return self.base_versions.get(vendor, [])

    def _get_microsoft_versions(self) -> List[str]:
        """获取 Microsoft OpenJDK 版本列表"""
        try:
            # 优先使用镜像源
            url = None
            if self.mirrors:
                url = self.mirrors.get_best_mirror("microsoft") + "versions.json"

            # 如果没有镜像源，使用官方源
            if not url:
                # 使用 Microsoft OpenJDK 的 API
                url = "https://aka.ms/microsoft-jdk/versions"
                response = self.session.get(url, timeout=10)
                if response.status_code == 200:
                    data = response.json()
                    versions = []
                    for version in data.get("versions", []):
                        major_version = version.get("major")
                        if (
                            major_version
                            and str(major_version) not in versions
                            and int(major_version) >= 8
                        ):
                            versions.append(str(major_version))
                    versions.sort(key=lambda x: int(x), reverse=True)
                    return versions

            # 如果获取失败，返回基础版本列表
            return self.base_versions["Microsoft OpenJDK"]
        except Exception as e:
            logger.error(
                _("downloader.error.fetch_microsoft_failed").format(error=str(e))
            )
            return self.base_versions["Microsoft OpenJDK"]
