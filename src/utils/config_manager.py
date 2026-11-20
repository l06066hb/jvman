import os
import json
import time
import threading
from functools import wraps
from loguru import logger
import sys
import re
import platform

# Windows 特定的导入
if platform.system() == "Windows":
    import winreg

# 自启动注册表值名。早期版本写入用的是 "JDK Version Manager"，
# 读取却查 "JVMan"，导致状态永远显示为未启用。
AUTO_START_VALUE_NAME = "JVMan"
AUTO_START_LEGACY_VALUE_NAMES = ("JDK Version Manager",)


def _locked(method):
    """用实例锁串行化配置读写

    更新检查线程会写 last_check_time 并落盘，UI 线程同时可能保存设置；
    两个线程一起 json.dump 同一个 dict 会抛 "dictionary changed size during
    iteration"，共用同一个 .tmp 文件名也会互相覆盖。
    """

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def get_app_root():
    """程序根目录：打包后为 exe 所在目录，开发环境为项目根目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class ConfigManager:
    """配置管理器（单例）"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not hasattr(self, "initialized"):
            self._lock = threading.RLock()
            self.user_config = {}  # 用户配置
            self.app_config = {}  # 程序配置
            self.user_config_file = self._get_user_config_file()
            self.app_config_file = self._get_app_config_file()
            self.first_launch = False  # 是否为首次启动（用户配置文件原本不存在）
            self.load()
            self.initialized = True

    def _get_user_config_file(self):
        """获取用户配置文件路径"""
        user_home = os.path.expanduser("~")
        if sys.platform == "win32":
            config_dir = os.path.join(os.getenv("APPDATA", user_home), "jvman")
        else:
            config_dir = os.path.join(user_home, ".jvman")

        os.makedirs(config_dir, exist_ok=True)
        return os.path.join(config_dir, "settings.json")

    def _get_app_config_file(self):
        """获取程序配置文件路径"""
        if getattr(sys, "frozen", False):
            base_path = os.path.dirname(sys.executable)
        else:
            base_path = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
        return os.path.join(base_path, "config", "app.json")

    def load(self):
        """加载配置"""
        self._load_app_config()
        self._load_user_config()

    def _load_app_config(self):
        """加载程序配置"""
        try:
            # 获取可能的配置文件路径
            app_dir = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            config_paths = [
                os.path.join(app_dir, "config", "app.json"),  # 开发环境
                os.path.join(app_dir, "bin", "config", "app.json"),  # 打包后的环境
            ]

            # 尝试加载配置文件
            for config_path in config_paths:
                if os.path.exists(config_path):
                    with open(config_path, "r", encoding="utf-8") as f:
                        self.app_config = json.load(f)
                        logger.debug(f"加载程序配置文件: {config_path}")
                        return True

            logger.error(f"程序配置文件不存在: {config_paths[-1]}")
            return False

        except Exception as e:
            logger.error(f"加载程序配置文件失败: {str(e)}")
            return False

    def _load_user_config(self):
        """加载用户配置"""
        try:
            if os.path.exists(self.user_config_file):
                with open(self.user_config_file, "r", encoding="utf-8") as f:
                    self.user_config = json.load(f)
                logger.debug(f"用户配置加载成功: {self.user_config_file}")
            else:
                logger.warning(f"用户配置文件不存在: {self.user_config_file}")
                # 标记为首次启动，供调用方决定是否弹出语言选择等引导
                self.first_launch = True
                self._create_default_user_config()
        except Exception as e:
            logger.error(f"加载用户配置失败: {str(e)}")
            # 先保留损坏的原文件再写默认配置，否则用户数据没有任何恢复机会
            self._backup_broken_config()
            # 配置文件损坏视为准首次启动，引导用户重新选择语言等设置
            self.first_launch = True
            self._create_default_user_config()

    def _backup_broken_config(self):
        """把无法解析的配置文件改名保留"""
        try:
            if not os.path.exists(self.user_config_file):
                return
            backup_file = f"{self.user_config_file}.broken-{int(time.time())}"
            os.replace(self.user_config_file, backup_file)
            logger.warning(f"配置文件无法解析，已备份为: {backup_file}")
        except Exception as e:
            logger.error(f"备份损坏的配置文件失败: {str(e)}")

    @_locked
    def save(self):
        """保存用户配置

        先写临时文件再原子替换。直接覆盖写时，如果进程在写入过程中退出，
        配置文件会变成半截 JSON，下次启动就会被当成损坏配置清空。
        """
        temp_file = f"{self.user_config_file}.tmp"
        try:
            os.makedirs(os.path.dirname(self.user_config_file), exist_ok=True)
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(self.user_config, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, self.user_config_file)
            logger.debug(f"用户配置保存成功: {self.user_config_file}")
            return True
        except Exception as e:
            logger.error(f"保存用户配置失败: {str(e)}")
            try:
                if os.path.exists(temp_file):
                    os.remove(temp_file)
            except OSError:
                pass
            return False

    def get(self, key, default=None):
        """获取配置项
        优先从用户配置获取，如果不存在则从程序配置获取
        """
        try:
            keys = key.split(".")

            # 优先从用户配置获取
            value = self.user_config
            for k in keys:
                if isinstance(value, dict):
                    value = value.get(k)
                    if value is None:
                        break
                else:
                    value = None
                    break

            # 如果用户配置中没有，从程序配置获取
            if value is None:
                value = self.app_config
                for k in keys:
                    if isinstance(value, dict):
                        value = value.get(k)
                        if value is None:
                            if k == "theme":  # 主题配置特殊处理
                                return "cyan"
                            return default
                    else:
                        if k == "theme":  # 主题配置特殊处理
                            return "cyan"
                        return default

            return value if value is not None else default

        except Exception:
            if key == "theme":  # 主题配置特殊处理
                return "cyan"
            return default

    @_locked
    def set(self, key, value):
        """设置用户配置项"""
        try:
            keys = key.split(".")
            config = self.user_config
            for k in keys[:-1]:
                config = config.setdefault(k, {})
            config[keys[-1]] = value
            return True
        except Exception as e:
            logger.error(f"设置配置失败: {str(e)}")
            return False

    def _create_default_user_config(self):
        """创建默认用户配置"""
        from .version_manager import version_manager

        user_home = os.path.expanduser("~")
        app_dir = os.path.join(user_home, ".jvman")

        self.user_config = {
            "language": version_manager.get_default_language(),
            "theme": "cyan",
            "jdk_store_path": os.path.join(app_dir, "jdk"),
            "junction_path": os.path.join(app_dir, "current"),
            "mapped_jdks": [],
            "downloaded_jdks": [],
            "jdks": [],
            "auto_start": False,
            "close_action": None,
            "auto_set_java_home": True,
            "auto_set_path": True,
            "auto_set_classpath": True,
            "update": {"auto_check": True, "last_check_time": None},
        }
        self.save()

    def add_mapped_jdk(self, jdk_info):
        """添加映射的JDK"""
        mapped_jdks = self.get("mapped_jdks", [])

        # 确保路径是绝对路径
        if "path" in jdk_info:
            jdk_info["path"] = os.path.abspath(jdk_info["path"])

        # 确保版本信息完整
        if "version" in jdk_info and not jdk_info["version"].startswith("1."):
            # 对于JDK 9及以上版本，保持原样
            version = jdk_info["version"]
        else:
            # 对于JDK 8及以下版本，确保使用完整版本号
            path = jdk_info.get("path", "")
            if "jdk1.8" in path:
                version_match = re.search(r"jdk1\.8\.0_(\d+)", path)
                if version_match:
                    version = f"1.8.0_{version_match.group(1)}"
                else:
                    version = "1.8.0"
            else:
                version = jdk_info.get("version", "")

        jdk_info["version"] = version

        # 检查是否已存在相同路径的JDK（使用绝对路径比较）
        for existing_jdk in mapped_jdks:
            try:
                existing_path = os.path.abspath(existing_jdk["path"])
                if os.path.samefile(existing_path, jdk_info["path"]):
                    # 更新现有JDK的信息
                    existing_jdk.update(jdk_info)
                    self.set("mapped_jdks", mapped_jdks)
                    self.save()
                    return True
            except Exception:
                continue

        mapped_jdks.append(jdk_info)
        self.set("mapped_jdks", mapped_jdks)
        self.save()
        return True

    def find_downloaded_duplicate(self, vendor, version, arch=""):
        """查找同发行商、同版本、同架构的已下载记录

        架构任一侧缺失时不参与比较，避免旧记录（没有 arch 字段）漏判。
        """
        for jdk in self.get("downloaded_jdks", []):
            if jdk.get("vendor") != vendor or jdk.get("version") != version:
                continue
            if arch and jdk.get("arch") and jdk.get("arch") != arch:
                continue
            return jdk
        return None

    def add_downloaded_jdk(self, jdk_info):
        """添加下载的JDK"""
        try:
            self.load()  # 重新加载配置
            downloaded_jdks = self.get("downloaded_jdks", [])

            # 确保路径是绝对路径
            if "path" in jdk_info:
                jdk_info["path"] = os.path.abspath(jdk_info["path"])

            # 确保版本信息完整
            if "version" in jdk_info and not jdk_info["version"].startswith("1."):
                version = jdk_info["version"]
            else:
                path = jdk_info.get("path", "")
                if "jdk1.8" in path:
                    version_match = re.search(r"jdk1\.8\.0_(\d+)", path)
                    if version_match:
                        version = f"1.8.0_{version_match.group(1)}"
                    else:
                        version = "1.8.0"
                else:
                    version = jdk_info.get("version", "")

            jdk_info["version"] = version

            # 检查是否已存在相同路径的JDK（使用绝对路径比较）
            for existing_jdk in downloaded_jdks:
                try:
                    existing_path = os.path.abspath(existing_jdk["path"])
                    if os.path.samefile(existing_path, jdk_info["path"]):
                        # 更新现有JDK的信息
                        existing_jdk.update(jdk_info)
                        self.set("downloaded_jdks", downloaded_jdks)
                        self.save()
                        logger.debug(f"更新已存在的JDK信息: {jdk_info}")
                        return True
                except Exception:
                    continue

            # 检查是否已存在相同版本和发行商的JDK
            vendor = jdk_info.get("vendor", "")
            arch = jdk_info.get("arch", "")
            duplicate = self.find_downloaded_duplicate(vendor, version, arch)
            if duplicate:
                logger.warning(
                    f"JDK {vendor} {version} 已存在，跳过添加: {duplicate.get('path')}"
                )
                return False

            # 如果没有 display_name，生成一个
            if "display_name" not in jdk_info:
                full_version = jdk_info.get("full_version", version)
                arch = jdk_info.get("arch", "")
                jdk_info["display_name"] = f"{vendor} JDK {full_version} ({arch})"

            jdk_info["type"] = "downloaded"
            downloaded_jdks.append(jdk_info)
            self.set("downloaded_jdks", downloaded_jdks)
            self.save()
            logger.debug(f"成功添加下载的JDK: {jdk_info}")
            return True

        except Exception as e:
            logger.error(f"添加下载的JDK失败: {str(e)}")
            raise Exception(f"添加下载的JDK失败: {str(e)}")

    def remove_jdk(self, jdk_path, is_mapped=False):
        """从配置中移除JDK"""
        try:
            if is_mapped:
                mapped_jdks = self.get("mapped_jdks", [])
                self.set(
                    "mapped_jdks",
                    [jdk for jdk in mapped_jdks if jdk["path"] != jdk_path],
                )
            else:
                downloaded_jdks = self.get("downloaded_jdks", [])
                self.set(
                    "downloaded_jdks",
                    [jdk for jdk in downloaded_jdks if jdk["path"] != jdk_path],
                )
                jdks = self.get("jdks", [])
                self.set("jdks", [jdk for jdk in jdks if jdk["path"] != jdk_path])

            self.save()
            return True
        except Exception as e:
            logger.error(f"从配置中移除JDK失败: {str(e)}")
            raise Exception(f"从配置中移除JDK失败: {str(e)}")

    def get_all_jdks(self):
        """获取所有JDK列表"""
        try:
            self.load()  # 重新加载配置

            jdks = []

            # 获取映射的JDK
            mapped_jdks = self.get("mapped_jdks", [])
            for jdk in mapped_jdks:
                if not jdk.get("type"):
                    jdk["type"] = "mapped"
                jdks.append(jdk)

            # 获取下载的JDK
            downloaded_jdks = self.get("downloaded_jdks", [])
            for jdk in downloaded_jdks:
                if not jdk.get("type"):
                    jdk["type"] = "downloaded"
                jdks.append(jdk)

            # 获取其他JDK
            other_jdks = self.get("jdks", [])
            jdks.extend(other_jdks)

            # 过滤重复的JDK
            unique_jdks = []
            paths = set()
            for jdk in jdks:
                if jdk["path"] not in paths:
                    paths.add(jdk["path"])
                    unique_jdks.append(jdk)

            return unique_jdks
        except Exception as e:
            logger.error(f"获取JDK列表失败: {str(e)}")
            return []

    def get_current_jdk(self):
        """获取当前使用的JDK信息"""
        junction_path = self.get_junction_path()
        if not junction_path or not os.path.exists(junction_path):
            return None

        try:
            # 获取软链接指向的实际路径
            real_path = os.path.realpath(junction_path)

            # 在所有JDK中查找匹配的
            for jdk in self.get_all_jdks():
                try:
                    if os.path.samefile(jdk["path"], real_path):
                        return jdk
                except Exception:
                    continue

            return None
        except Exception as e:
            logger.error(f"获取当前JDK失败: {str(e)}")
            return None

    def _get_autostart_command(self):
        """开机启动命令

        打包后直接指向 exe（sys.executable 就是安装目录下的 jvman.exe，
        按 __file__ 推算会多出一层 bin）；路径加引号，避免装在 Program Files
        下被空格截断。开发环境用 pythonw 跑入口脚本。
        """
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'

        entry = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "src",
            "main.py",
        )
        python = sys.executable
        pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
        if os.path.exists(pythonw):
            python = pythonw
        return f'"{python}" "{entry}"'

    def set_auto_start(self, enabled):
        """设置自启动状态"""
        try:
            if platform.system() == "Windows":
                key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
                command = self._get_autostart_command()

                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE
                ) as key:
                    if enabled:
                        winreg.SetValueEx(
                            key, AUTO_START_VALUE_NAME, 0, winreg.REG_SZ, command
                        )
                        # 清掉旧版本留下的值名，避免同一程序两条自启动
                        for legacy_name in AUTO_START_LEGACY_VALUE_NAMES:
                            try:
                                winreg.DeleteValue(key, legacy_name)
                            except FileNotFoundError:
                                pass
                    else:
                        for value_name in (
                            AUTO_START_VALUE_NAME,
                            *AUTO_START_LEGACY_VALUE_NAMES,
                        ):
                            try:
                                winreg.DeleteValue(key, value_name)
                            except FileNotFoundError:
                                pass
            else:
                # Unix 系统（Mac/Linux）的自启动设置
                user_home = os.path.expanduser("~")
                autostart_dir = os.path.join(user_home, ".config", "autostart")
                desktop_file = os.path.join(autostart_dir, "jvman.desktop")

                if enabled:
                    # 创建自启动目录
                    os.makedirs(autostart_dir, exist_ok=True)

                    exe_path = self._get_autostart_command()

                    # 创建 .desktop 文件
                    with open(desktop_file, "w") as f:
                        f.write(f"""[Desktop Entry]
Type=Application
Name=JVMan
Exec={exe_path}
Terminal=false
Categories=Development;
""")
                else:
                    # 删除自启动文件
                    if os.path.exists(desktop_file):
                        os.remove(desktop_file)

            self.set("auto_start", enabled)
            self.save()
            return True
        except Exception as e:
            logger.error(f"设置自启动失败: {str(e)}")
            return False

    def get_auto_start_status(self):
        """获取自启动状态"""
        if platform.system() == "Windows":
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run",
                    0,
                    winreg.KEY_READ,
                ) as key:
                    for value_name in (
                        AUTO_START_VALUE_NAME,
                        *AUTO_START_LEGACY_VALUE_NAMES,
                    ):
                        try:
                            winreg.QueryValueEx(key, value_name)
                            return True
                        except FileNotFoundError:
                            continue
                    return False
            except OSError:
                return False
        else:
            # 在 Linux/macOS 上检查自启动配置
            user_home = os.path.expanduser("~")
            autostart_dir = os.path.join(user_home, ".config", "autostart")
            desktop_file = os.path.join(autostart_dir, "jvman.desktop")
            return os.path.exists(desktop_file)

    def get_config_dir(self):
        """获取配置目录路径"""
        user_home = os.path.expanduser("~")
        if sys.platform == "win32":
            config_dir = os.path.join(os.getenv("APPDATA", user_home), "jvman")
        else:
            config_dir = os.path.join(user_home, ".jvman")
        os.makedirs(config_dir, exist_ok=True)
        return config_dir

    def resolve_path(self, path):
        """把配置里的相对路径解析为绝对路径

        配置中保存的是相对程序根目录的路径（如 "jdk"）。直接把它交给
        os.makedirs / open 时，会按进程当前工作目录解析，装到 Program Files
        后当前目录可能是只读的，文件就落到意想不到的地方。
        """
        if not path:
            return ""
        if os.path.isabs(path):
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(get_app_root(), path))

    def get_jdk_store_path(self):
        """JDK 存储目录的绝对路径"""
        return self.resolve_path(self.get("jdk_store_path") or "jdk")

    def get_junction_path(self):
        """当前版本软链接的绝对路径"""
        return self.resolve_path(self.get("junction_path") or "current")

    def add_jdk(self, jdk_info):
        """添加JDK到配置"""
        try:
            # 确保版本信息完整
            if "version" in jdk_info and not jdk_info["version"].startswith("1."):
                # 对于JDK 9及以上版本，保持原样
                version = jdk_info["version"]
            else:
                # 对于JDK 8及以下版本，确保使用完整版本号
                path = jdk_info.get("path", "")
                if "jdk1.8" in path:
                    version_match = re.search(r"jdk1\.8\.0_(\d+)", path)
                    if version_match:
                        version = f"1.8.0_{version_match.group(1)}"
                    else:
                        version = "1.8.0"
                else:
                    version = jdk_info.get("version", "")

            jdk_info["version"] = version

            if jdk_info.get("type") == "mapped":
                return self.add_mapped_jdk(jdk_info)
            elif jdk_info.get("type") == "downloaded":
                return self.add_downloaded_jdk(jdk_info)
            else:
                # 获取当前的JDK列表
                jdks = self.get("jdks", [])

                # 检查是否已存在相同路径的JDK
                for jdk in jdks:
                    if jdk["path"] == jdk_info["path"]:
                        # 如果存在，更新信息
                        jdk.update(jdk_info)
                        self.save()
                        return True

                # 如果不存在，添加到列表
                jdks.append(jdk_info)
                self.set("jdks", jdks)
                self.save()
                return True

        except Exception as e:
            logger.error(f"添加JDK到配置失败: {str(e)}")
            raise Exception(f"添加JDK到配置失败: {str(e)}")
