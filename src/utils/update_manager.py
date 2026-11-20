import os
import sys
import json
import requests
from datetime import datetime, timedelta
from loguru import logger
from PyQt6.QtCore import QObject, pyqtSignal, QThread
import time
import re

from .config_manager import ConfigManager
from .i18n_manager import i18n_manager
from .security_manager import SecurityManager

# 使用正确的国际化方法
_ = i18n_manager.get_text


class UpdateCheckThread(QThread):
    """在后台线程执行更新检查

    check_update() 会同步发多个 HTTP 请求（每个超时 5 秒），在 UI 线程调用
    时启动阶段会整窗卡住十几秒。
    """

    def __init__(self, manager):
        super().__init__()
        self._manager = manager

    def run(self):
        try:
            self._manager.check_update()
        except Exception as e:
            logger.error(f"检查更新线程异常: {str(e)}")
            self._manager.check_update_complete.emit(False, str(e))


class UpdateDownloadThread(QThread):
    """在后台线程下载更新包

    download_update() 会同步读取几十 MB，原先在对话框里用
    QTimer.singleShot 调用，实际仍跑在 UI 线程，下载期间整个窗口失去响应。
    """

    def __init__(self, manager, url, target_path, expected_hash=None):
        super().__init__()
        self._manager = manager
        self._url = url
        self._target_path = target_path
        self._expected_hash = expected_hash

    def run(self):
        try:
            # is_downloading 已由 download_update_async() 在 UI 线程置位，
            # 这里不能再用它判断「是否已在下载」，否则会把自己挡在门外
            self._manager.download_update(
                self._url, self._target_path, self._expected_hash, _prestarted=True
            )
        except Exception as e:
            logger.error(f"更新包下载线程异常: {str(e)}")
            self._manager.is_downloading = False
            self._manager.download_error.emit(
                _("update.error.unexpected").format(error=str(e))
            )


class UpdateManager(QObject):
    """更新管理器（单例）"""

    _instance = None

    # 定义信号
    update_available = pyqtSignal(dict)  # 有更新可用时发出
    update_not_available = pyqtSignal()  # 没有更新时发出
    download_progress = pyqtSignal(int)  # 下载进度
    download_complete = pyqtSignal(str)  # 下载完成，参数为下载文件路径
    download_error = pyqtSignal(str)  # 下载错误，参数为错误信息
    # 用户主动取消与真实错误分开：取消不该弹「下载失败」，退出程序时更是
    # 不能在 UI 线程里弹模态框把退出流程卡住
    download_cancelled = pyqtSignal()
    check_update_complete = pyqtSignal(bool, str)  # 检查更新完成信号（是否成功，消息）
    show_error = pyqtSignal(str, str)  # 显示错误消息信号（标题，消息）

    def __new__(cls):
        if cls._instance is None:
            # 创建实例时就调用父类的 __init__
            cls._instance = super(UpdateManager, cls).__new__(cls)
            # 立即调用父类的 __init__
            QObject.__init__(cls._instance)
        return cls._instance

    def __init__(self):
        # 不需要再调用 super().__init__()，因为在 __new__ 中已经调用了
        if not hasattr(self, "initialized"):
            self.config_manager = ConfigManager()
            self.security = SecurityManager()
            self.last_check_time = None
            self.is_manual_check = False  # 是否是手动检查
            self.is_downloading = False  # 添加下载状态标志
            self.update_notification_shown = False  # 添加标志位，表示是否已显示更新通知
            self._check_thread = None  # 后台检查线程
            self._download_thread = None  # 后台下载线程
            self.initialized = True

    def _get_installation_type(self):
        """获取当前安装类型（便携版/安装版）"""
        try:
            # 首先检查安装标记文件
            install_marker = os.path.join(os.path.dirname(sys.executable), ".installer")
            if os.path.exists(install_marker):
                return "installer"

            # 通过特定文件或注册表项来判断是否为安装版
            if sys.platform == "win32":
                # Windows下检查是否存在注册表项
                import winreg

                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\JVMan", 0, winreg.KEY_READ
                    ) as key:
                        return "installer"
                except WindowsError:
                    return "portable"
            else:
                # Linux/macOS下检查是否在系统目录
                exe_path = sys.executable
                system_paths = ["/usr/bin", "/usr/local/bin", "/opt"]
                return (
                    "installer"
                    if any(path in exe_path for path in system_paths)
                    else "portable"
                )
        except Exception as e:
            logger.warning(f"无法确定安装类型，默认使用便携版: {str(e)}")
            return "portable"

    def _get_candidate_sources(self):
        """返回按优先级排列的更新源。

        配置里 update.platform 指定了某个源时仍然把它排在最前，但保留另一个
        源兜底：Gitee 与 GitHub 的发布节奏并不一致，写死单一源时只要那个源
        版本落后或临时不可用，用户就收不到更新。
        """
        configured = self.config_manager.get("update.platform", "auto")
        sources = []
        if configured in ("github", "gitee"):
            sources.append(configured)
        for source in ("github", "gitee"):
            if source not in sources:
                sources.append(source)
        return sources

    def _get_source_urls(self, source):
        """取某个源的 URL 配置，缺失时返回 None

        逐键读取而不是先取 update.{source} 子树：ConfigManager.get() 一旦在
        用户配置里找到同名子树就整体返回，用户改过其中一个键时，程序配置里
        的其它键（比如 api_url）就被遮蔽了。

        download_url 也必须存在：只有 api_url 的源能查到版本号，却拼不出
        可下载的地址，一旦它的版本号最高，整个检查就会卡在「链接非法」上。
        """
        prefix = f"update.{source}"
        api_url = self.config_manager.get(f"{prefix}.api_url")
        download_url = self.config_manager.get(f"{prefix}.download_url")
        if not api_url or not download_url:
            return None
        raw_url = self.config_manager.get(f"{prefix}.raw_url", "") or ""
        return {
            "source": source,
            "api_url": api_url,
            "raw_url": raw_url,
            "download_url": download_url,
            "releases_url": self.config_manager.get(f"{prefix}.releases_url", "") or "",
            "changelog_url": f"{raw_url}/{self._get_changelog_path()}",
        }

    def _collect_release_candidates(self):
        """查询各源的 latest release，返回可用结果与失败原因。

        不再「测速选最快」：Gitee 的 latest 可能比 GitHub 旧一个版本，按延迟
        选源会让用户永远看不到新版本。这里收集所有源的版本号，由调用方取最大
        的那个。请求失败的原因会带回去，避免只提示一句「所有源均不可用」。
        """
        timeout = self.config_manager.get("update.source_timeout", 5000) / 1000
        candidates = []
        errors = []

        for source in self._get_candidate_sources():
            urls = self._get_source_urls(source)
            if not urls:
                errors.append(f"{source}: missing url config")
                continue
            if not self.security.validate_url(urls["api_url"]):
                errors.append(f"{source}: invalid api url")
                continue
            try:
                response = requests.get(
                    urls["api_url"],
                    headers=self._get_request_headers(),
                    timeout=timeout,
                    verify=True,
                )
                if response.status_code == 404:
                    errors.append(f"{source}: {_('update.error.no_release')}")
                    continue
                if response.status_code != 200:
                    errors.append(f"{source}: HTTP {response.status_code}")
                    continue

                latest = response.json()
                tag = str(latest.get("tag_name") or "").strip()
                version = tag.lstrip("vV")
                if not version:
                    errors.append(f"{source}: missing tag_name")
                    continue
                candidates.append((version, urls, latest))
            except requests.exceptions.Timeout:
                errors.append(f"{source}: {_('update.error.timeout')}")
            except requests.exceptions.RequestException as e:
                errors.append(f"{source}: {e}")
            except Exception as e:
                errors.append(f"{source}: {e}")

        # 先比版本号；版本相同时优先 GitHub：它的 Release 资产最全，
        # Gitee 上偶尔只建了 tag 却没传安装包。
        candidates.sort(
            key=lambda item: (
                self._version_key(item[0]),
                1 if item[1]["source"] == "github" else 0,
            ),
            reverse=True,
        )
        return candidates, errors

    @staticmethod
    def _version_key(version):
        """把版本号转成可比较的元组，非数字后缀按 0 处理"""
        parts = []
        for chunk in str(version).lstrip("vV").split("."):
            digits = ""
            for char in chunk:
                if char.isdigit():
                    digits += char
                else:
                    break
            parts.append(int(digits) if digits else 0)
        return tuple(parts) if parts else (0,)

    def _fetch_release_manifest(self, urls, version):
        """取 release.json 里的文件清单 {文件名: (大小, sha256)}，拿不到返回 None。

        release.json 是构建时生成的清单，作为 Release 附件上传，路径是
        {download_url}/v{version}/release.json。早期实现拼的是 raw 仓库地址
        加 tag（raw_url/v{version}/release.json），那个路径并不存在，导致
        哈希校验从未真正生效。
        """
        timeout = self.config_manager.get("update.source_timeout", 5000) / 1000
        try:
            response = requests.get(
                f"{urls['download_url']}/v{version}/release.json",
                timeout=timeout,
                verify=True,
                headers=self._get_request_headers(),
            )
            if response.status_code != 200:
                logger.warning(f"读取 release.json 失败: HTTP {response.status_code}")
                return None
            files = {}
            for item in response.json().get("files", []):
                name = item.get("name")
                if name:
                    files[name] = (item.get("size"), item.get("sha256"))
            return files
        except Exception as e:
            logger.warning(f"读取 release.json 失败: {str(e)}")
            return None

    def _fetch_release_file_meta(self, urls, version, file_name, manifest=None):
        """取目标包的体积与 sha256，缺失时返回 (None, None)。

        清单里查不到时退回构建脚本生成的 {file}.sha256 附件。
        """
        if manifest is None:
            manifest = self._fetch_release_manifest(urls, version)
        if manifest is not None:
            if file_name in manifest:
                return manifest[file_name]
            logger.warning(f"release.json 中没有 {file_name} 的记录")

        timeout = self.config_manager.get("update.source_timeout", 5000) / 1000
        try:
            response = requests.get(
                f"{urls['download_url']}/v{version}/{file_name}.sha256",
                timeout=timeout,
                verify=True,
                headers=self._get_request_headers(),
            )
            if response.status_code == 200:
                token = (response.text.strip().split() or [""])[0]
                if re.fullmatch(r"[0-9a-fA-F]{64}", token):
                    return None, token.lower()
        except Exception as e:
            logger.warning(f"读取 {file_name}.sha256 失败: {str(e)}")

        return None, None

    def _build_update_info(self, latest_version, urls, latest):
        """组装更新信息，返回 (update_info, error)"""
        install_type = self._get_installation_type()
        platform = self._get_platform()
        arch = self._get_arch()

        download_url = self._build_package_url(
            urls["download_url"], latest_version, platform, arch, install_type
        )
        if not self.security.validate_url(download_url):
            return None, _("update.error.invalid_api_url")

        # 清单一次拿全，既能查体积/哈希，也能判断某个形式的包到底发布了没有
        manifest = self._fetch_release_manifest(urls, latest_version)
        file_name = os.path.basename(download_url)

        # 清单里没有当前形式的包时换成另一种形式。典型场景：macOS 只发布
        # dmg，而便携版分支拼出来的是 -macos-x64.zip，下载必然 404。
        alt_install_type = "installer" if install_type == "portable" else "portable"
        alt_url = self._build_package_url(
            urls["download_url"], latest_version, platform, arch, alt_install_type
        )
        if (
            manifest
            and file_name not in manifest
            and os.path.basename(alt_url) in manifest
        ):
            logger.warning(
                f"发布清单里没有 {file_name}，改用 {os.path.basename(alt_url)}"
            )
            download_url = alt_url
            file_name = os.path.basename(download_url)
            install_type, alt_install_type = alt_install_type, install_type
            alt_url = self._build_package_url(
                urls["download_url"], latest_version, platform, arch, alt_install_type
            )

        package_type = (
            _("update.package_type.installer")
            if install_type == "installer"
            else _("update.package_type.portable")
        )
        file_size, sha256 = self._fetch_release_file_meta(
            urls, latest_version, file_name, manifest
        )
        # 更新说明优先用解析出的「当前版本」段落：Release body 通常是整份
        # CHANGELOG，直接展示会把所有历史版本都列出来。
        changelog_content = self._get_changelog_content(urls, latest_version)
        release_notes = changelog_content or latest.get("body") or ""

        update_info = {
            "version": latest_version,
            "download_url": download_url,
            "changelog": changelog_content,
            "release_notes": release_notes,
            "package_type": package_type,
            "file_size": file_size,
            "sha256": sha256,
            "source": urls["source"],
            "changelog_url": urls.get("changelog_url") or urls.get("releases_url"),
        }

        # 提供另一种安装形式的下载链接（便携版 <-> 安装版）
        update_info["alternative_package"] = {
            "url": alt_url,
            "type": (
                _("update.package_type.installer")
                if install_type == "portable"
                else _("update.package_type.portable")
            ),
        }
        return update_info, None

    def _emit_check_failed(self, message):
        """统一处理检查失败的提示与信号"""
        if self.is_manual_check:
            self.show_error.emit(_("update.dialog.title"), message)
        self.check_update_complete.emit(False, message)

    def _record_check_time(self, reached_source=True):
        """记录本次检查时间，供自动检查的间隔判断使用

        早期版本只写了内存里的 last_check_time，配置里始终是 None，
        于是每次启动都会重新检查。

        连不上任何源时会把 reached_source 记为 False：那种情况只等半小时
        就重试，否则用户在启动瞬间断一下网，当天就再也看不到更新提示了。
        """
        now = datetime.now()
        self.last_check_time = now
        try:
            self.config_manager.set("update.last_check_time", now.isoformat())
            self.config_manager.set("update.last_check_ok", bool(reached_source))
            self.config_manager.save()
        except Exception as e:
            logger.warning(f"记录更新检查时间失败: {str(e)}")

    def _get_changelog_path(self, locale=None):
        """获取对应语言的更新日志路径"""
        if not locale:
            locale = i18n_manager.get_current_locale()

        changelog_config = self.config_manager.get("update.changelog", {})
        if not changelog_config:
            return "CHANGELOG.md"

        if locale in changelog_config.get("i18n", {}):
            return changelog_config["i18n"][locale]
        return changelog_config.get("default", "CHANGELOG.md")

    def _parse_changelog(self, content, version):
        """解析更新日志获取指定版本的更新内容"""
        try:
            # 查找指定版本的更新内容
            version_pattern = rf"## \[{version}\][^\n]*\n\n(.*?)(?=\n## \[|$)"
            match = re.search(version_pattern, content, re.DOTALL)
            if match:
                return match.group(1).strip()
            return None
        except Exception as e:
            logger.error(f"解析更新日志失败: {str(e)}")
            return None

    def _get_changelog_content(self, urls, version, locale=None):
        """获取更新日志内容"""
        try:
            # 获取对应语言的更新日志路径
            changelog_path = self._get_changelog_path(locale)
            if not changelog_path:
                logger.warning("未找到更新日志路径配置")
                return None

            # 构建更新日志URL
            raw_url = urls.get("raw_url") or ""
            if not raw_url:
                logger.warning("更新源没有配置 raw_url，跳过更新日志")
                return None
            changelog_url = f"{raw_url}/{changelog_path}"

            # 验证URL
            if not self.security.validate_url(changelog_url):
                logger.warning(f"无效的更新日志 URL: {changelog_url}")
                return None

            try:
                # 获取更新日志内容
                response = requests.get(
                    changelog_url,
                    timeout=self.config_manager.get("update.source_timeout", 5000)
                    / 1000,
                    verify=True,
                    headers=self._get_request_headers(),
                )

                if response.status_code != 200:
                    logger.warning(f"获取更新日志失败: HTTP {response.status_code}")
                    return None

                # 使用配置的编码读取内容
                encoding = self.config_manager.get("update.changelog.encoding", "utf-8")
                content = response.content.decode(encoding)

                # 解析指定版本的更新内容
                changelog_content = self._parse_changelog(content, version)
                if not changelog_content:
                    logger.warning(f"未找到版本 {version} 的更新说明")
                    return None

                return changelog_content

            except requests.exceptions.RequestException as e:
                logger.warning(f"请求更新日志失败: {str(e)}")
                return None
            except Exception as e:
                logger.warning(f"处理更新日志失败: {str(e)}")
                return None

        except Exception as e:
            logger.error(f"获取更新日志内容失败: {str(e)}")
            return None

    def check_update(self):
        """检查更新（由后台线程调用）

        逐个查询候选源的 latest release，取版本号最大的一个：Gitee 的发布
        可能落后于 GitHub，按延迟选源会漏掉新版本。
        """
        reached_source = False
        try:
            current_version = str(self.config_manager.get("version") or "0")
            candidates, errors = self._collect_release_candidates()
            reached_source = bool(candidates)

            if not candidates:
                details = "\n".join(errors) if errors else _(
                    "update.error.no_available_source"
                )
                self._emit_check_failed(
                    _("update.error.all_sources_failed").format(details=details)
                )
                return

            latest_version, urls, latest = candidates[0]
            if self._version_compare(latest_version, current_version) > 0:
                update_info, error = self._build_update_info(
                    latest_version, urls, latest
                )
                if error:
                    self._emit_check_failed(error)
                    return
                logger.info(
                    f"发现新版本 {latest_version}（{urls['source']}），"
                    f"当前 {current_version}"
                )
                # 注意不要在这里置 update_notification_shown：本方法跑在
                # 工作线程，update_available 是队列投递，等槽函数执行时标志位
                # 已经是 True，自动检查的提示会被静默吞掉。
                self.update_available.emit(update_info)
            elif self.is_manual_check:
                # 有新版本时走 update_available，这里只处理「已是最新」
                self.check_update_complete.emit(
                    True, _("update.status.latest_version")
                )

        except Exception as e:
            logger.exception("检查更新失败")
            self._emit_check_failed(
                _("update.status.process_failed").format(error=str(e))
            )
        finally:
            self._record_check_time(reached_source)

    def download_update_async(self, url, target_path, expected_hash=None):
        """在后台线程下载更新包，返回是否真的启动"""
        if self.is_downloading:
            return False
        if self._download_thread is not None and self._download_thread.isRunning():
            logger.debug("更新包下载已在进行中，忽略重复请求")
            return False

        # 必须在这里同步置位：线程从 start() 到真正被调度执行之间有窗口期，
        # 用户在这个窗口里点「取消」时，cancel_download() 会因标志还是 False
        # 而什么都不做，结果是取消无效、包照样下完，而且线程活着会挡掉重试。
        self.is_downloading = True
        try:
            self._download_thread = UpdateDownloadThread(
                self, url, target_path, expected_hash
            )
            self._download_thread.finished.connect(self._on_download_thread_finished)
            self._download_thread.start()
        except Exception as e:
            self.is_downloading = False
            self._download_thread = None
            logger.error(f"启动更新包下载线程失败: {str(e)}")
            self.download_error.emit(
                _("update.error.unexpected").format(error=str(e))
            )
            return False
        return True

    def _on_download_thread_finished(self):
        """下载线程退出后释放对象"""
        thread = self.sender()
        if thread is self._download_thread:
            self._download_thread = None
        if thread:
            thread.deleteLater()

    def _abort_download(self, message):
        """结束下载状态并发出错误信号"""
        self.is_downloading = False
        self.download_error.emit(message)
        return False

    def download_update(self, url, target_path, expected_hash=None, _prestarted=False):
        """下载更新（同步实现，由 UpdateDownloadThread 调用）

        expected_hash 来自 release.json / .sha256 附件，提供时会校验下载结果；
        此前只比对 content-length，服务端被替换或链路被劫持时无法发现。
        下载先写 .part 临时文件，校验通过后再原子替换，避免中途失败留下一个
        看起来「已完成」的残缺安装包。

        _prestarted 表示调用方（download_update_async）已经把 is_downloading
        置位，此处不要再把自己当成「已在下载」而直接退出。
        """
        # 临时文件名必须唯一：取消后立刻重下时，旧线程的 finally 会删掉
        # 自己的 .part，如果两个线程共用一个名字，删掉的就是新线程正在写的
        # 那份文件。
        temp_path = f"{target_path}.{time.time_ns()}.part"
        download_success = False
        response = None

        try:
            if _prestarted:
                # 启动方在轮到本线程执行前就被取消了，安静退出（取消方已经
                # 发过 download_cancelled，这里再发一次会让界面重复收尾）
                if not self.is_downloading:
                    return False
            else:
                if self.is_downloading:
                    return False
                self.is_downloading = True
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            self.download_progress.emit(0)

            response = requests.get(
                url,
                stream=True,
                verify=True,
                timeout=self.config_manager.get("update.source_timeout", 5000) / 1000,
            )
            if response.status_code != 200:
                return self._abort_download(
                    _("update.error.download_failed").format(
                        status=response.status_code
                    )
                )

            total_size = int(response.headers.get("content-length", 0))
            # content-length 缺失时没有百分比可算，用 -1 让对话框切成忙碌态；
            # 否则进度条会一直停在 0%，用户会以为卡死
            unknown_total = total_size <= 0
            if unknown_total:
                logger.warning("更新包响应缺少 content-length，进度条改用忙碌态")
                self.download_progress.emit(-1)

            block_size = 256 * 1024
            downloaded = 0
            last_progress_update = -1
            last_progress_time = 0.0

            with open(temp_path, "wb") as f:
                for data in response.iter_content(block_size):
                    if not self.is_downloading:
                        return False
                    if not data:
                        continue

                    downloaded += len(data)
                    f.write(data)

                    if unknown_total:
                        current_time = time.time()
                        if current_time - last_progress_time >= 0.5:
                            self.download_progress.emit(-1)
                            last_progress_time = current_time
                        continue
                    current_progress = min(99, int(downloaded * 100 / total_size))
                    current_time = time.time()
                    if (
                        current_progress > last_progress_update
                        and current_time - last_progress_time >= 0.1
                    ):
                        self.download_progress.emit(current_progress)
                        last_progress_update = current_progress
                        last_progress_time = current_time

            if downloaded == 0:
                return self._abort_download(_("update.error.incomplete"))
            if total_size > 0 and downloaded != total_size:
                logger.error(
                    f"下载不完整: 已下载 {downloaded} 字节，总大小 {total_size} 字节"
                )
                return self._abort_download(_("update.error.incomplete"))

            if expected_hash and not self.security.verify_file_hash(
                temp_path, expected_hash
            ):
                logger.error("更新包哈希校验失败，已删除下载的文件")
                return self._abort_download(_("update.error.hash_mismatch"))

            os.replace(temp_path, target_path)
            download_success = True
            self.is_downloading = False
            self.download_progress.emit(100)
            self.download_complete.emit(target_path)
            return True

        except requests.exceptions.ChunkedEncodingError:
            # 服务端提前断开、实际字节少于 content-length。别把 urllib3 的
            # "Connection broken: IncompleteRead(...)" 原文丢给用户。
            logger.error("更新包传输中断（响应被提前关闭）")
            return self._abort_download(_("update.error.incomplete"))
        except requests.exceptions.Timeout:
            return self._abort_download(_("update.error.timeout"))
        except requests.exceptions.ConnectionError:
            return self._abort_download(_("update.error.connection"))
        except Exception as e:
            return self._abort_download(
                _("update.error.unexpected").format(error=str(e))
            )
        finally:
            self.is_downloading = False
            try:
                if response is not None:
                    response.close()
            except Exception as e:
                logger.error(f"清理下载资源失败: {str(e)}")
            if not download_success and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception as e:
                    logger.error(f"清理未完成的更新包失败: {str(e)}")

    def cancel_download(self):
        """取消下载

        用专用信号而不是 download_error：取消是用户的正常操作，不该弹
        「下载失败」。退出程序时也会走到这里，而错误槽里是模态提示框，
        会把退出流程卡在 UI 线程上。

        置完标志后短暂等线程退出：用户取消后往往立刻重试，线程若还在收尾，
        紧接着的 download_update_async() 会以「上一轮还没结束」被拒。
        下载循环每 256KB 查一次标志，正常几十毫秒就退出了。
        """
        if not self.is_downloading:
            return
        self.is_downloading = False
        thread = self._download_thread
        if thread is not None and thread.isRunning():
            if not thread.wait(1000):
                logger.warning("更新包下载线程未能在 1 秒内退出")
        self.download_cancelled.emit()

    def _version_compare(self, ver1, ver2):
        """比较版本号，支持 1.0.13 / v1.0.13 / 1.0.13-rc1 等形式"""
        try:
            v1 = self._version_key(ver1)
            v2 = self._version_key(ver2)
            return (v1 > v2) - (v1 < v2)
        except Exception:
            return 0

    def _get_platform(self):
        """获取平台标识"""
        if sys.platform == "win32":
            return "windows"
        elif sys.platform == "darwin":
            return "macos"
        else:
            return "linux"

    def _get_arch(self):
        """获取当前机器架构，归一化为 x64 / arm64"""
        import platform as _plat

        machine = (_plat.machine() or "").lower()
        if machine in ("x86_64", "amd64", "x64"):
            return "x64"
        if machine in ("arm64", "aarch64"):
            return "arm64"
        return machine or "unknown"

    def _get_installer_ext(self, platform=None):
        """根据平台返回安装包扩展名"""
        platform = platform or self._get_platform()
        return {
            "windows": "exe",
            "macos": "dmg",
            "linux": "deb",
        }.get(platform, "zip")

    def _build_package_url(
        self, base_download_url, version, platform, arch, install_type
    ):
        """拼接下载包的 URL

        - 安装版: jvman-{version}-{platform}-{arch}-setup.{ext}
        - 便携版: jvman-{version}-{platform}-{arch}.zip
        """
        if install_type == "installer":
            ext = self._get_installer_ext(platform)
            filename = f"jvman-{version}-{platform}-{arch}-setup.{ext}"
        else:
            filename = f"jvman-{version}-{platform}-{arch}.zip"
        return f"{base_download_url}/v{version}/{filename}"

    def _get_random_user_agent(self):
        """生成随机的 User-Agent"""
        chrome_versions = ["120.0.0.0", "119.0.0.0", "118.0.0.0", "117.0.0.0"]
        platforms = {
            "windows": {"os": "Windows NT 10.0; Win64; x64", "platform": '"Windows"'},
            "darwin": {
                "os": "Macintosh; Intel Mac OS X 10_15_7",
                "platform": '"macOS"',
            },
            "linux": {"os": "X11; Linux x86_64", "platform": '"Linux"'},
        }

        platform_key = self._get_platform()
        platform_info = platforms.get(platform_key, platforms["windows"])
        chrome_version = chrome_versions[int(time.time()) % len(chrome_versions)]

        return {
            "user_agent": f'Mozilla/5.0 ({platform_info["os"]}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36',
            "platform": platform_info["platform"],
        }

    def _get_request_headers(self):
        """获取请求头

        不要声明 br：requests 只有在装了 brotli 时才能解压，显式写进
        Accept-Encoding 会让服务端返回 Brotli 压缩体，response.json()
        拿到的是没解压的字节，直接解析失败。
        """
        browser_info = self._get_random_user_agent()
        return {
            "Accept": "application/json,application/vnd.github.v3+json",
            "User-Agent": browser_info["user_agent"],
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": browser_info["platform"],
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }

    def should_check_updates(self):
        """是否应该执行自动检查"""
        try:
            # 检查是否启用了自动更新
            if not self.config_manager.get("update.auto_check", True):
                logger.debug(_("log.debug.auto_update_disabled"))
                return False

            # 获取上次检查时间
            last_check = self.config_manager.get("update.last_check_time")
            if last_check:
                try:
                    last_check = datetime.fromisoformat(last_check)
                except (TypeError, ValueError):
                    logger.warning(_("log.warning.invalid_check_time"))
                    return True

                # 配置里是秒（86400 = 一天）；早期代码按小时解释，
                # 24 会被当成 24 小时、86400 会被当成 9.8 年。
                interval_seconds = self.config_manager.get(
                    "update.check_interval", 24 * 3600
                )
                try:
                    interval_seconds = int(interval_seconds)
                except (TypeError, ValueError):
                    interval_seconds = 24 * 3600
                if 0 < interval_seconds < 3600:
                    interval_seconds *= 3600

                # 上次一个源都没连上：半小时后就可以再试。否则早上开机时
                # 断了一下网，用户当天就再也收不到更新提示了。
                if not self.config_manager.get("update.last_check_ok", True):
                    interval_seconds = min(interval_seconds, 30 * 60)

                if datetime.now() - last_check < timedelta(seconds=interval_seconds):
                    logger.debug(f"距离上次检查不足 {interval_seconds} 秒，跳过")
                    return False

            return True
        except Exception as e:
            logger.error(_("log.error.check_update_failed").format(error=str(e)))
            return False

    def reset_check_state(self):
        """重置检查状态

        不要重置 is_downloading：自动检查是定时触发的，如果它顺手清掉下载
        标志，正在进行的更新包下载会在下一次循环里被当成「已取消」。
        """
        self.is_manual_check = False
        self.update_notification_shown = False

    def manual_check_update(self):
        """手动检查更新"""
        self.reset_check_state()  # 先重置状态
        self.is_manual_check = True  # 设置为手动检查
        self.check_update_async()

    def auto_check_update(self):
        """自动检查更新"""
        self.reset_check_state()  # 先重置状态
        self.check_update_async()

    def check_update_async(self):
        """在后台线程检查更新，避免阻塞界面"""
        if self._check_thread is not None and self._check_thread.isRunning():
            logger.debug("更新检查正在进行中，忽略重复请求")
            return
        self._check_thread = UpdateCheckThread(self)
        self._check_thread.finished.connect(self._on_check_thread_finished)
        self._check_thread.start()

    def _on_check_thread_finished(self):
        """检查线程退出后释放对象"""
        thread = self.sender()
        if thread is self._check_thread:
            self._check_thread = None
        if thread:
            thread.deleteLater()

    def get_update_save_path(self):
        """获取更新文件保存路径

        优先放在程序目录（便携版替换后可直接覆盖），不可写时退回用户主目录。
        便携版经常被放在 Program Files 之类只读位置，原实现直接抛
        PermissionError，用户只能看到一句「没有写入权限」。
        """
        if getattr(sys, "frozen", False):
            app_updates = os.path.join(os.path.dirname(sys.executable), "updates")
        else:
            app_updates = os.path.join(
                os.path.dirname(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                ),
                "updates",
            )

        last_error = None
        for updates_dir in (
            app_updates,
            os.path.join(os.path.expanduser("~"), ".jvman", "updates"),
        ):
            try:
                os.makedirs(updates_dir, exist_ok=True)
                test_file = os.path.join(updates_dir, ".write_test")
                with open(test_file, "w") as f:
                    f.write("test")
                os.remove(test_file)
                return updates_dir
            except Exception as e:
                last_error = e
                logger.warning(f"更新目录不可写，改用备用位置: {updates_dir} ({e})")

        logger.error(
            _("log.error.get_update_path_failed").format(error=str(last_error))
        )
        raise PermissionError(_("update.error.no_permission"))
