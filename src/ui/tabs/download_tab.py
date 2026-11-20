import os
import time
import zipfile
import hashlib
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QComboBox,
    QProgressBar,
    QMessageBox,
    QGroupBox,
    QFrame,
    QScrollArea,
    QDialog,
    QDialogButtonBox,
)
from PyQt6.QtCore import pyqtSignal, Qt, QThread, QSize, QDateTime, QTimer
from PyQt6.QtGui import QIcon
from utils.jdk_downloader import JDKDownloader
from utils.i18n_manager import i18n_manager
import shutil
import logging
from datetime import datetime
import requests
from utils.version_cache import VersionCache
import platform

# 获取logger
logger = logging.getLogger(__name__)

_ = i18n_manager.get_text
i18n_manager.language_changed.connect(lambda: logger.debug("Language changed"))


logger.debug(f"Translation test - install.confirm.title: {_('install.confirm.title')}")


class ConfirmDialog(QDialog):
    """安装确认对话框"""

    def __init__(self, file_path, parent=None):
        super().__init__(parent)
        self.setWindowTitle(_("install.confirm.title"))
        self.setFixedWidth(450)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(15)
        layout.setContentsMargins(20, 20, 20, 20)

        # 标题
        title_label = QLabel(_("install.confirm.title"))
        title_label.setStyleSheet("""
            QLabel {
                color: #1a73e8;
                font-size: 16px;
                font-weight: bold;
            }
        """)
        layout.addWidget(title_label)

        # 信息容器
        info_frame = QFrame()
        info_frame.setStyleSheet("""
            QFrame {
                background-color: #F8F9FA;
                border-radius: 6px;
                padding: 15px;
            }
        """)
        info_layout = QVBoxLayout(info_frame)
        info_layout.setSpacing(10)

        # 计算文件大小和MD5
        file_size = os.path.getsize(file_path)
        md5_hash = self.calculate_md5(file_path)

        # 文件信息
        file_name_label = QLabel(
            f"{_('install.confirm.filename')}: {os.path.basename(file_path)}"
        )
        file_size_label = QLabel(
            f"{_('install.confirm.filesize')}: {self.format_size(file_size)}"
        )
        md5_label = QLabel(f"MD5: {md5_hash}")

        for label in [file_name_label, file_size_label, md5_label]:
            label.setStyleSheet("""
                QLabel {
                    color: #2C3E50;
                    font-family: "Segoe UI", "Microsoft YaHei";
                }
            """)
            info_layout.addWidget(label)

        layout.addWidget(info_frame)

        # 提示文本
        hint_label = QLabel(_("install.confirm.hint"))
        hint_label.setStyleSheet("""
            QLabel {
                color: #666666;
                font-size: 12px;
            }
        """)
        hint_label.setWordWrap(True)
        layout.addWidget(hint_label)

        # 按钮
        button_box = QDialogButtonBox()
        install_button = QPushButton(_("install.confirm.button.install"))
        cancel_button = QPushButton(_("install.confirm.button.cancel"))

        install_button.setStyleSheet("""
            QPushButton {
                padding: 8px 20px;
                border: none;
                border-radius: 4px;
                background-color: #1a73e8;
                color: white;
                font-weight: bold;
                min-width: 80px;
            }
            QPushButton:hover {
                background-color: #1557b0;
            }
            QPushButton:pressed {
                background-color: #0d47a1;
            }
        """)

        cancel_button.setStyleSheet("""
            QPushButton {
                padding: 8px 20px;
                border: 1px solid #E0E0E0;
                border-radius: 4px;
                background-color: white;
                color: #666666;
                min-width: 80px;
            }
            QPushButton:hover {
                background-color: #F5F5F5;
            }
            QPushButton:pressed {
                background-color: #E0E0E0;
            }
        """)

        button_box.addButton(install_button, QDialogButtonBox.ButtonRole.AcceptRole)
        button_box.addButton(cancel_button, QDialogButtonBox.ButtonRole.RejectRole)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)

        layout.addWidget(button_box)

    def calculate_md5(self, file_path):
        """计算文件MD5值"""
        md5_hash = hashlib.md5()
        with open(file_path, "rb") as f:
            # 分块读取大文件
            for chunk in iter(lambda: f.read(4096), b""):
                md5_hash.update(chunk)
        return md5_hash.hexdigest()

    def format_size(self, size):
        """格式化文件大小"""
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024.0:
                return f"{size:.2f} {unit}"
            size /= 1024.0
        return f"{size:.2f} TB"


class ProgressDialog(QDialog):
    """进度对话框"""

    # 取消由外部统一处理：直接 reject 会让窗口立刻消失，用户看不到
    # 「正在取消」，而下载线程其实还在退出过程中。
    cancel_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(_("progress.dialog.title"))
        self.setFixedSize(400, 200)  # 增加对话框高度
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(15)
        layout.setContentsMargins(20, 20, 20, 20)

        # 状态标签
        self.status_label = QLabel(_("progress.dialog.status.preparing"))
        self.status_label.setStyleSheet("""
            QLabel {
                color: #1a73e8;
                font-size: 14px;
                font-weight: bold;
            }
        """)
        layout.addWidget(self.status_label)

        # 详细信息标签
        self.detail_label = QLabel()
        self.detail_label.setStyleSheet("""
            QLabel {
                color: #666666;
                font-size: 12px;
            }
        """)
        self.detail_label.setWordWrap(True)  # 允许文本换行
        layout.addWidget(self.detail_label)

        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setMinimum(0)
        self.progress_bar.setMaximum(100)
        self.progress_bar.setValue(0)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                border: none;
                border-radius: 6px;
                text-align: center;
                background-color: #F0F0F0;
                height: 12px;
                font-size: 10px;
                margin: 10px 0;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #1a73e8,
                    stop:0.5 #34A853,
                    stop:1 #1a73e8);
                border-radius: 6px;
            }
        """)
        layout.addWidget(self.progress_bar)

        # 添加弹性空间
        layout.addStretch()

        # 按钮容器
        self.button_container = QWidget()
        button_layout = QHBoxLayout(self.button_container)
        button_layout.setSpacing(10)
        button_layout.setContentsMargins(0, 0, 0, 10)  # 减少底部边距

        # 手动下载按钮
        self.manual_download_button = QPushButton(_("progress.dialog.button.manual"))
        # 计算文本宽度并设置合适的按钮大小
        font_metrics = self.manual_download_button.fontMetrics()
        text_width = font_metrics.horizontalAdvance(self.manual_download_button.text())
        # 设置按钮宽度为文本宽度加上左右padding（40px）和边框（2px）
        button_width = text_width + 45 + 2
        # 确保最小宽度不小于100px
        button_width = max(100, button_width)
        self.manual_download_button.setFixedSize(button_width, 32)
        self.manual_download_button.setStyleSheet("""
            QPushButton {
                padding: 6px 20px;
                border: 1px solid #1a73e8;
                border-radius: 4px;
                background-color: white;
                color: #1a73e8;
                font-weight: bold;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: #F5F5F5;
            }
            QPushButton:pressed {
                background-color: #E8F0FE;
            }
        """)
        self.manual_download_button.clicked.connect(self.open_manual_download)
        self.manual_download_button.hide()

        # 连接语言变更信号以更新按钮大小
        i18n_manager.language_changed.connect(self._update_button_size)

        # 取消按钮
        self.cancel_button = QPushButton(_("progress.dialog.button.cancel"))
        self.cancel_button.setFixedSize(100, 32)
        self.cancel_button.setStyleSheet("""
            QPushButton {
                padding: 6px 20px;
                border: 1px solid #E0E0E0;
                border-radius: 4px;
                background-color: white;
                color: #666666;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: #F5F5F5;
            }
            QPushButton:pressed {
                background-color: #E0E0E0;
            }
        """)
        self.cancel_button.clicked.connect(self.cancel_requested.emit)

        # 完成按钮
        self.close_button = QPushButton(_("progress.dialog.button.complete"))
        self.close_button.setFixedSize(100, 32)
        self.close_button.setStyleSheet("""
            QPushButton {
                padding: 6px 20px;
                border: none;
                border-radius: 4px;
                background-color: #1a73e8;
                color: white;
                font-weight: bold;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: #1557b0;
            }
            QPushButton:pressed {
                background-color: #0d47a1;
            }
            QPushButton:disabled {
                background-color: #E0E0E0;
                color: #999999;
            }
        """)
        self.close_button.clicked.connect(self.accept)
        self.close_button.hide()

        button_layout.addWidget(self.manual_download_button)
        button_layout.addWidget(self.cancel_button)
        button_layout.addWidget(self.close_button)

        layout.addWidget(self.button_container)

        # 存储手动下载链接
        self.manual_download_url = ""

        # 设置进度条动画定时器
        self.animation_timer = QTimer(self)
        self.animation_timer.timeout.connect(self.update_progress_gradient)
        self.gradient_offset = 0.0

        # 添加vendor和version属性
        self.vendor = None
        self.version = None
        self.manual_download_url = None

    def update_progress_gradient(self):
        """更新进度条渐变动画"""
        self.gradient_offset = (self.gradient_offset + 0.02) % 1.0
        gradient = f"""
            QProgressBar::chunk {{
                background: qlineargradient(x1:{self.gradient_offset}, y1:0, x2:{self.gradient_offset + 1}, y2:0,
                    stop:0 #1a73e8,
                    stop:0.5 #34A853,
                    stop:1 #1a73e8);
                border-radius: 6px;
            }}
        """
        current_style = self.progress_bar.styleSheet()
        base_style = current_style.split("QProgressBar::chunk")[0]
        self.progress_bar.setStyleSheet(base_style + gradient)

    def set_progress(self, current, total, phase=None):
        """更新进度"""
        if total > 0:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            percentage = (current / total) * 100
            self.progress_bar.setValue(int(percentage))

            # 启动进度条动画
            if not self.animation_timer.isActive():
                self.animation_timer.start(50)  # 50ms 更新一次

            if phase == _("progress.dialog.phase.downloading"):
                self.status_label.setText(_("progress.dialog.status.downloading"))
                self.detail_label.setText(
                    _("progress.dialog.detail.downloading").format(
                        downloaded=current / 1024 / 1024,  # 转换为MB
                        total=total / 1024 / 1024,  # 转换为MB
                        percentage=percentage,
                    )
                )
            elif phase == _("progress.dialog.phase.installing"):
                self.status_label.setText(_("progress.dialog.status.installing"))
                self.detail_label.setText(
                    _("progress.dialog.detail.installing").format(
                        current=current, total=total, percentage=percentage
                    )
                )
        elif phase == _("progress.dialog.phase.downloading"):
            # 服务端没有返回 content-length：进度条切成忙碌态，
            # 只显示已下载量，避免界面看起来停在 0% 不动。
            self.status_label.setText(_("progress.dialog.status.downloading"))
            self.detail_label.setText(
                _("progress.dialog.detail.downloading_unknown").format(
                    downloaded=current / 1024 / 1024
                )
            )
            if self.progress_bar.maximum() != 0:
                self.progress_bar.setRange(0, 0)

    def set_complete(self, success=True, is_download=True):
        """设置完成状态"""
        # 停止进度条动画
        self.animation_timer.stop()

        if success:
            if is_download:
                self.status_label.setText(_("progress.dialog.status.download.complete"))
                self.detail_label.setText(_("progress.dialog.detail.download.complete"))
            else:
                self.status_label.setText(_("progress.dialog.status.install.complete"))
                self.detail_label.setText(_("progress.dialog.detail.install.complete"))

            self.status_label.setStyleSheet("""
                QLabel {
                    color: #34A853;
                    font-size: 14px;
                    font-weight: bold;
                }
            """)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            self.progress_bar.setStyleSheet("""
                QProgressBar {
                    border: none;
                    border-radius: 6px;
                    text-align: center;
                    background-color: #F0F0F0;
                    height: 12px;
                    font-size: 10px;
                    margin: 10px 0;
                }
                QProgressBar::chunk {
                    background: #34A853;
                    border-radius: 6px;
                }
            """)

            self.close_button.setEnabled(True)
            self.close_button.show()
            self.cancel_button.hide()
            self.manual_download_button.hide()
        else:
            self.status_label.setText(_("progress.dialog.status.failed"))
            self.status_label.setStyleSheet("""
                QLabel {
                    color: #EA4335;
                    font-size: 14px;
                    font-weight: bold;
                }
            """)
            self.progress_bar.setStyleSheet("""
                QProgressBar {
                    border: none;
                    border-radius: 6px;
                    text-align: center;
                    background-color: #F0F0F0;
                    height: 12px;
                    font-size: 10px;
                    margin: 10px 0;
                }
                QProgressBar::chunk {
                    background: #EA4335;
                    border-radius: 6px;
                }
            """)

            self.close_button.setEnabled(True)
            self.close_button.show()
            self.cancel_button.hide()

    def show_error(self, message):
        """显示错误信息"""
        self.status_label.setText(_("progress.dialog.status.download.failed"))
        self.detail_label.setText(
            _("progress.dialog.detail.error").format(message=message)
        )
        self.close_button.setEnabled(True)
        self.close_button.show()
        self.cancel_button.hide()

    def show_manual_download_hint(self, vendor, version):
        """显示手动下载提示"""
        # 保存vendor和version信息
        self.vendor = vendor
        self.version = version

        self.status_label.setText(_("progress.dialog.status.manual.required"))
        self.status_label.setStyleSheet("""
            QLabel {
                color: #F29900;
                font-size: 14px;
                font-weight: bold;
            }
        """)

        # 根据不同发行版提供不同的下载链接和提示
        if vendor == "Oracle JDK":
            self.manual_download_url = f"https://www.oracle.com/java/technologies/downloads/#java{version}-windows"
            self.detail_label.setText(_("progress.dialog.detail.manual.oracle"))
        elif vendor == "OpenJDK":
            self.manual_download_url = f"https://jdk.java.net/{version}"
            self.detail_label.setText(_("progress.dialog.detail.manual.openjdk"))
        else:
            self.detail_label.setText(_("progress.dialog.detail.manual.other"))

        self.manual_download_button.show()
        self.close_button.show()
        self.cancel_button.hide()
        self.close_button.setEnabled(True)

    def open_manual_download(self):
        """打开手动下载页面"""
        try:
            import webbrowser

            # 使用保存的vendor和version信息
            if not self.vendor or not self.version:
                QMessageBox.warning(
                    self,
                    _("download.manual.error.title"),
                    _("download.manual.error.no_info"),
                )
                return

            # 根据不同发行版构建下载URL
            if self.vendor == "Oracle JDK":
                url = f"https://www.oracle.com/java/technologies/downloads/#java{self.version}-windows"
            elif self.vendor == "OpenJDK":
                url = f"https://jdk.java.net/{self.version}"
            elif "Temurin" in self.vendor or "Adoptium" in self.vendor:
                url = f"https://adoptium.net/temurin/releases/?version={self.version}"
            elif "Corretto" in self.vendor:
                url = f"https://docs.aws.amazon.com/corretto/latest/corretto-{self.version}-ug/downloads-list.html"
            elif "Zulu" in self.vendor:
                url = "https://www.azul.com/downloads/"
            else:
                url = None

            if url:
                webbrowser.open(url)
            else:
                QMessageBox.warning(
                    self,
                    _("download.manual.error.title"),
                    _("download.manual.error.no_url"),
                )
        except Exception as e:
            logger.error(f"打开下载页面失败: {str(e)}")
            QMessageBox.warning(
                self,
                _("download.manual.error.title"),
                _("download.manual.error.failed").format(error=str(e)),
            )

    def closeEvent(self, event):
        """关闭事件处理"""
        self.animation_timer.stop()  # 停止动画
        if self.close_button.isVisible():
            event.accept()
        else:
            event.ignore()  # 如果还在进行中，阻止关闭

    def hideEvent(self, event):
        """隐藏时停止渐变定时器

        reject() 只隐藏窗口，不会触发 closeEvent。下载取消后如果不停表，
        隐藏的进度条会被 50ms 的定时器持续刷样式，既耗 CPU 又会让对话框
        对象永远留着。
        """
        self.animation_timer.stop()
        super().hideEvent(event)

    def _update_button_size(self):
        """更新按钮大小"""
        if hasattr(self, "manual_download_button"):
            # 更新按钮文本
            self.manual_download_button.setText(_("progress.dialog.button.manual"))
            # 重新计算并设置按钮大小
            font_metrics = self.manual_download_button.fontMetrics()
            text_width = font_metrics.horizontalAdvance(
                self.manual_download_button.text()
            )
            button_width = max(100, text_width + 40 + 2)
            self.manual_download_button.setFixedSize(button_width, 32)


class DownloadTab(QWidget):
    """下载标签页"""

    # 定义信号
    jdk_downloaded = pyqtSignal(str, str, str, str)  # 版本，路径，安装时间，导入时间

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.downloader = JDKDownloader()
        # 必须在 init_ui 之前连接：后台同步线程可能很快完成
        self.downloader.versions_updated.connect(self.on_versions_updated)
        self._version_source = "builtin"
        self._version_status_key = "checking"
        self.progress_dialog = None
        self.download_thread = None
        self.install_thread = None
        self.is_downloading = False  # 添加下载状态标志

        # 初始化版本缓存
        self.version_cache = VersionCache(self.config.get_config_dir())

        self.init_ui()
        self.connect_signals()
        # 连接语言切换信号
        i18n_manager.language_changed.connect(self._update_texts)

        # 后台线程在 JDKDownloader() 构造时就启动了，可能在 connect 之前结束。
        # 事件循环启动后补发一次结果，避免离线时界面永远停在「正在检查」。
        QTimer.singleShot(0, self._replay_last_version_update)

    def _replay_last_version_update(self):
        """补发在信号连接之前就完成的同步结果。"""
        if self._version_status_key != "checking":
            return
        payload = self.downloader.replay_last_update()
        if payload:
            self.on_versions_updated(payload)

    def _update_texts(self):
        """更新界面文本"""
        # 更新选择区域组标题
        select_group = self.findChild(QGroupBox, "select_group")
        if select_group:
            select_group.setTitle(_("download.group.select"))

        # 更新版本信息组标题
        info_group = self.findChild(QGroupBox, "info_group")
        if info_group:
            info_group.setTitle(_("download.group.info"))

        # 更新发行商标签
        vendor_label = self.findChild(QLabel, "vendor_label")
        if vendor_label:
            vendor_label.setText(_("download.label.vendor"))

        # 更新版本标签
        version_label = self.findChild(QLabel, "version_label")
        if version_label:
            version_label.setText(_("download.label.version"))

        # 更新按钮文本
        if hasattr(self, "refresh_button"):
            self.refresh_button.setText(_("download.button.refresh"))
        if hasattr(self, "download_button"):
            self.download_button.setText(_("download.button.download"))

        # 更新发行商列表
        if hasattr(self, "vendor_combo"):
            # 列表内容不随语言变化，重建时屏蔽信号：clear()/addItems() 会连续
            # 触发 currentTextChanged，把用户已选的版本冲掉并重建一轮列表。
            current_vendor = self.vendor_combo.currentText()
            self.vendor_combo.blockSignals(True)
            try:
                self.vendor_combo.clear()
                self.vendor_combo.addItems(
                    [
                        "Oracle JDK",
                        "OpenJDK",
                        "Eclipse Temurin (Adoptium)",
                        "Microsoft OpenJDK",
                        "Amazon Corretto",
                        "Azul Zulu",
                    ]
                )
                # 尝试恢复之前选择的发行商
                index = self.vendor_combo.findText(current_vendor)
                if index >= 0:
                    self.vendor_combo.setCurrentIndex(index)
            finally:
                self.vendor_combo.blockSignals(False)

        # 如果有版本信息显示，更新版本信息。用 currentData() 判断：
        # 列表为空时 currentText() 是「暂无可用版本」占位文案，拿它去查
        # 详情会白发一次网络请求。
        if hasattr(self, "version_combo") and self.version_combo.currentData():
            self.on_version_changed(self.version_combo.currentText())

        # 语言切换后重刷来源提示
        self._set_version_status(self._version_status_key)

    def init_ui(self):
        """初始化界面"""
        layout = QVBoxLayout(self)
        layout.setSpacing(20)

        # 创建选择区域组
        select_group = QGroupBox(_("download.group.select"))
        select_group.setObjectName("select_group")  # 添加对象名
        select_group.setFixedHeight(120)
        select_group.setStyleSheet("""
            QGroupBox {
                font-weight: bold;
                border: 1px solid #E0E0E0;
                border-radius: 6px;
                margin-top: 12px;
                padding-top: 10px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }
        """)
        select_layout = QVBoxLayout(select_group)
        select_layout.setSpacing(15)

        # 发行版和版本选择行
        selection_layout = QHBoxLayout()

        # 发行版选择
        vendor_container = QWidget()
        vendor_layout = QVBoxLayout(vendor_container)
        vendor_layout.setSpacing(5)
        vendor_label = QLabel(_("download.label.vendor"))
        vendor_label.setObjectName("vendor_label")  # 添加对象名
        vendor_label.setStyleSheet("font-weight: bold; color: #666666;")
        self.vendor_combo = QComboBox()
        self.vendor_combo.setStyleSheet("""
            QComboBox {
                padding: 5px;
                border: 1px solid #E0E0E0;
                border-radius: 4px;
                background-color: #FFFFFF;
                min-width: 200px;
            }
            QComboBox::drop-down {
                border: none;
                padding-right: 10px;
            }
            QComboBox::down-arrow {
                image: url(resources/icons/down-arrow.png);
            }
            QComboBox QAbstractItemView {
                border: 1px solid #E0E0E0;
                border-radius: 4px;
                background-color: white;
                selection-background-color: #F5F5F5;
            }
        """)
        self.vendor_combo.addItems(
            [
                "Oracle JDK",
                "OpenJDK",
                "Eclipse Temurin (Adoptium)",
                "Microsoft OpenJDK",
                "Amazon Corretto",
                "Azul Zulu",
            ]
        )
        vendor_layout.addWidget(vendor_label)
        vendor_layout.addWidget(self.vendor_combo)

        # 版本选择
        version_container = QWidget()
        version_layout = QVBoxLayout(version_container)
        version_layout.setSpacing(5)
        version_label = QLabel(_("download.label.version"))
        version_label.setObjectName("version_label")  # 添加对象名
        version_label.setStyleSheet("font-weight: bold; color: #666666;")
        self.version_combo = QComboBox()
        self.version_combo.setStyleSheet(self.vendor_combo.styleSheet())
        version_layout.addWidget(version_label)
        version_layout.addWidget(self.version_combo)
        # 版本清单来源提示（在线同步 / 离线兜底 / 检查中）
        self.version_source_label = QLabel("")
        self.version_source_label.setObjectName("version_source_label")
        # 只设字号，颜色继承控件调色板，浅色/深色主题下都可读
        self.version_source_label.setStyleSheet("font-size: 11px;")
        version_layout.addWidget(self.version_source_label)

        # 刷新和下载按钮容器
        button_container = QWidget()
        button_layout = QVBoxLayout(button_container)
        button_layout.setSpacing(5)
        button_layout.addWidget(QLabel())  # 占位对齐

        button_group = QHBoxLayout()

        self.refresh_button = QPushButton(_("download.button.refresh"))
        self.refresh_button.setIcon(
            QIcon(
                os.path.join(
                    os.path.dirname(
                        os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                    ),
                    "resources",
                    "icons",
                    "refresh.png",
                )
            )
        )
        self.refresh_button.setStyleSheet("""
            QPushButton {
                padding: 5px 15px;
                border: 1px solid #E0E0E0;
                border-radius: 4px;
                background-color: #FFFFFF;
            }
            QPushButton:hover {
                background-color: #F5F5F5;
            }
            QPushButton:pressed {
                background-color: #E0E0E0;
            }
        """)

        self.download_button = QPushButton(_("download.button.download"))
        self.download_button.setIcon(
            QIcon(
                os.path.join(
                    os.path.dirname(
                        os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                    ),
                    "resources",
                    "icons",
                    "download.png",
                )
            )
        )
        self.download_button.setStyleSheet("""
            QPushButton {
                padding: 5px 15px;
                border: none;
                border-radius: 4px;
                background-color: #1a73e8;
                color: white;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1557b0;
            }
            QPushButton:pressed {
                background-color: #0d47a1;
            }
            QPushButton:disabled {
                background-color: #E0E0E0;
                color: #999999;
            }
        """)

        button_group.addWidget(self.refresh_button)
        button_group.addWidget(self.download_button)
        button_layout.addLayout(button_group)

        # 添加到选择布局
        selection_layout.addWidget(vendor_container)
        selection_layout.addWidget(version_container)
        selection_layout.addWidget(button_container)
        selection_layout.addStretch()

        select_layout.addLayout(selection_layout)

        # 版本信息区域
        info_group = QGroupBox(_("download.group.info"))
        info_group.setObjectName("info_group")  # 添加对象名
        info_group.setStyleSheet(select_group.styleSheet())
        info_layout = QVBoxLayout(info_group)
        info_layout.setSpacing(0)
        info_layout.setContentsMargins(12, 20, 12, 12)

        # 创建滚动区域
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background-color: transparent;
            }
            QScrollBar:vertical {
                border: none;
                background: transparent;
                width: 4px;
                margin: 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(0, 0, 0, 0.2);
                min-height: 30px;
                border-radius: 2px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(0, 0, 0, 0.3);
                width: 8px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: none;
            }
        """)

        # 创建版本信息容器
        info_container = QFrame()
        info_container.setStyleSheet("""
            QFrame {
                background-color: #FFFFFF;
                border-radius: 6px;
                padding: 15px;
            }
        """)
        info_container_layout = QVBoxLayout(info_container)
        info_container_layout.setContentsMargins(15, 15, 15, 15)
        info_container_layout.setSpacing(0)

        self.version_info_label = QLabel()
        self.version_info_label.setWordWrap(True)
        self.version_info_label.setTextFormat(Qt.TextFormat.RichText)
        self.version_info_label.setOpenExternalLinks(True)
        self.version_info_label.setStyleSheet("""
            QLabel {
                font-family: "Segoe UI", "Microsoft YaHei";
                line-height: 1.6;
            }
        """)
        info_container_layout.addWidget(self.version_info_label)
        info_container_layout.addStretch()

        scroll.setWidget(info_container)
        info_layout.addWidget(scroll)

        layout.addWidget(select_group)
        layout.addWidget(info_group, 1)

        # 初始化版本列表
        self.refresh_versions()

        # 默认选择最新版本
        if self.version_combo.count() > 0:
            self.version_combo.setCurrentIndex(0)  # 选择第一个版本（最新版本）
            self.on_version_changed(
                self.version_combo.currentText()
            )  # 触发版本变更事件

    def connect_signals(self):
        """连接信号"""
        self.refresh_button.clicked.connect(self.on_refresh_clicked)
        self.download_button.clicked.connect(self.start_download)
        self.vendor_combo.currentTextChanged.connect(self.on_vendor_changed)
        self.version_combo.currentTextChanged.connect(self.on_version_changed)

    def show_progress_dialog(self, title):
        """显示进度对话框"""
        if not self.progress_dialog:
            self.progress_dialog = ProgressDialog(self)
            # 连接取消信号：由 cancel_operation 统一收尾，取消期间显示
            # 「正在取消」，等线程清理完再关窗口
            self.progress_dialog.cancel_requested.connect(self.cancel_operation)

        self.progress_dialog.setWindowTitle(title)
        self.progress_dialog.progress_bar.setRange(0, 100)
        self.progress_dialog.progress_bar.setValue(0)
        self.progress_dialog.status_label.setText(_("progress.dialog.status.preparing"))
        self.progress_dialog.detail_label.setText("")
        self.progress_dialog.close_button.hide()
        self.progress_dialog.cancel_button.show()
        self.progress_dialog.cancel_button.setEnabled(True)
        self.progress_dialog.manual_download_button.hide()
        self.progress_dialog.show()

    def _close_progress_dialog(self):
        """关闭并销毁进度对话框

        只 reject() 会留下一个隐藏的对话框对象，它的 50ms 动画定时器
        仍在跑；反复取消几次就会堆起一串看不见的定时器。
        """
        if not self.progress_dialog:
            return
        dialog = self.progress_dialog
        self.progress_dialog = None
        dialog.reject()
        dialog.deleteLater()

    def cancel_operation(self):
        """取消当前操作"""
        try:
            if self.download_thread and self.download_thread.isRunning():
                # 更新进度对话框状态
                if self.progress_dialog:
                    self.progress_dialog.status_label.setText(
                        _("progress.dialog.status.cancelling")
                    )
                    self.progress_dialog.detail_label.setText(
                        _("progress.dialog.detail.cleaning")
                    )
                    self.progress_dialog.cancel_button.setEnabled(False)

                # 只置取消标志，清理与关对话框由线程的信号驱动
                self.download_thread.cancel()
                return

            if self.install_thread and self.install_thread.isRunning():
                thread = self.install_thread
                thread.cancel()
                # 有限等待：解压线程每个条目检查一次取消标志，通常很快退出；
                # 无上限的 wait() 会把界面卡死。
                if thread.wait(3000):
                    thread.deleteLater()
                    self.install_thread = None
                else:
                    logger.warning("安装线程未能在 3 秒内退出，等待其自行结束")

            # 如果没有活动的线程，直接关闭对话框
            self.is_downloading = False
            self._close_progress_dialog()

        except Exception as e:
            logger.error(_("log.error.cancel_failed").format(error=str(e)))
            if self.progress_dialog:
                self.progress_dialog.show_error(
                    _("progress.dialog.error.cancel_failed").format(error=str(e))
                )

    def on_download_cleanup_complete(self):
        """下载取消后的清理完成回调

        线程已经在 run() 的 finally 里关掉句柄、删掉半截文件，这里只负责
        收界面，不再 wait()（会阻塞 UI）也不在这里 deleteLater（线程可能
        还没真正退出）。
        """
        try:
            thread = self.sender()
            if thread is not self.download_thread:
                # 旧线程的清理信号：用户取消后马上又点了下载，此时
                # progress_dialog 已经是新任务的，不能关掉它
                logger.debug("忽略已替换的下载线程的清理信号")
                return

            self.is_downloading = False
            self._close_progress_dialog()
        except Exception as e:
            logger.error(f"处理清理完成事件失败: {str(e)}")

    def on_download_thread_finished(self):
        """下载线程退出后释放对象

        取消分支不会发 download_finished，只靠 cleanup_complete；如果取消
        请求恰好落在 run() 已经结束之后，清理信号就不会再发出来，这里兜底
        把对话框收掉。
        """
        thread = self.sender()
        is_current = thread is self.download_thread
        if is_current:
            self.download_thread = None
            # 取消请求可能落在 run() 结束之后，这时 cleanup_complete 不会再发，
            # 兜底把进度对话框收掉
            if self.is_downloading:
                self.is_downloading = False
                self._close_progress_dialog()

        if thread:
            thread.deleteLater()

    def update_download_progress(self, current, total):
        """更新下载进度"""
        if self.progress_dialog and not self.progress_dialog.isHidden():
            self.progress_dialog.set_progress(
                current, total, _("progress.dialog.phase.downloading")
            )

    def update_install_progress(self, current, total):
        """更新安装进度"""
        if self.progress_dialog and not self.progress_dialog.isHidden():
            self.progress_dialog.set_progress(
                current, total, _("progress.dialog.phase.installing")
            )

    def on_download_complete(self, success, message):
        """下载完成回调"""
        try:
            if success:
                # 检查可能的文件名（同时支持 .zip 和 .tar.gz）
                possible_files = [
                    os.path.join(self.target_dir, f"jdk-{self.version}.zip"),
                    os.path.join(self.target_dir, f"jdk-{self.version}.tar.gz"),
                ]

                # 查找实际存在的文件
                file_path = None
                for possible_file in possible_files:
                    if os.path.exists(possible_file):
                        file_path = possible_file
                        break

                if file_path:
                    logger.debug(f"找到下载文件: {file_path}")
                    # 验证文件格式
                    try:
                        with open(file_path, "rb") as f:
                            magic_bytes = f.read(4)

                            # 检查文件格式
                            is_zip = magic_bytes.startswith(b"PK\x03\x04")
                            is_gzip = magic_bytes.startswith(b"\x1f\x8b\x08")

                            if not (is_zip or is_gzip):
                                logger.error(f"文件格式无效: {file_path}")
                                self.progress_dialog.show_error(
                                    _("download.error.invalid_format")
                                )
                                # 删除无效文件
                                try:
                                    os.remove(file_path)
                                except Exception as e:
                                    logger.error(f"删除无效文件失败: {str(e)}")
                                return

                            # 确保文件扩展名与实际格式匹配
                            expected_ext = ".zip" if is_zip else ".tar.gz"
                            if not file_path.endswith(expected_ext):
                                new_path = os.path.splitext(file_path)[0] + expected_ext
                                try:
                                    os.rename(file_path, new_path)
                                    file_path = new_path
                                    logger.debug(f"重命名文件为: {new_path}")
                                except Exception as e:
                                    logger.error(f"重命名文件失败: {str(e)}")
                                    return

                    except Exception as e:
                        logger.error(f"验证文件格式失败: {str(e)}")
                        self.progress_dialog.show_error(
                            _("download.error.verify_failed")
                        )
                        return

                    # 显示安装确认对话框
                    confirm_dialog = ConfirmDialog(file_path, self)
                    if confirm_dialog.exec() == QDialog.DialogCode.Accepted:
                        # 用户确认安装，开始安装过程
                        self.progress_dialog.set_complete(True, True)
                        self.start_install(file_path)
                    else:
                        # 用户取消安装，但保留下载的文件。
                        # 用 reject() 而不是 close()：closeEvent 在「完成」
                        # 按钮还没显示时会拒绝关闭，对话框会卡在屏幕上。
                        self._close_progress_dialog()
                        QMessageBox.information(
                            self,
                            _("download.complete.title"),
                            _("download.complete.message").format(version=self.version),
                        )
                else:
                    # 记录更详细的调试信息
                    logger.error(f"未找到下载文件，检查的路径: {possible_files}")
                    logger.error(f"目标目录内容: {os.listdir(self.target_dir)}")
                    self.progress_dialog.show_error(_("download.error.file_not_found"))
            else:
                # 如果消息中包含手动下载的指导，显示手动下载提示
                if (
                    "请按以下步骤" in message
                    or "需要登录" in message
                    or "手动下载" in message
                ):
                    self.progress_dialog.show_manual_download_hint(
                        self.vendor_combo.currentText(),
                        self.version_combo.currentData(),
                    )
                else:
                    # 显示错误信息，并添加手动下载按钮
                    self.progress_dialog.status_label.setText(
                        _("download.status.failed")
                    )
                    self.progress_dialog.detail_label.setText(
                        _("download.error.with_manual").format(message=message)
                    )
                    self.progress_dialog.show_manual_download_hint(
                        self.vendor_combo.currentText(),
                        self.version_combo.currentData(),
                    )
        except Exception as e:
            logger.error(f"处理下载完成回调失败: {str(e)}")
            if self.progress_dialog:
                self.progress_dialog.show_error(
                    _("download.error.process_failed").format(error=str(e))
                )
        finally:
            # 重置下载状态
            self.is_downloading = False

    def start_install(self, file_path):
        """开始安装程序"""
        try:
            # 验证文件是否存在
            if not os.path.exists(file_path):
                logger.error(f"安装文件不存在: {file_path}")
                raise Exception(_("install.error.file_not_found"))

            # 验证文件大小
            file_size = os.path.getsize(file_path)
            if file_size == 0:
                logger.error("安装文件大小为0")
                raise Exception(_("install.error.empty_file"))

            # 检查文件格式
            with open(file_path, "rb") as f:
                magic_bytes = f.read(4)
                is_zip = magic_bytes.startswith(b"PK\x03\x04")
                is_gzip = magic_bytes.startswith(b"\x1f\x8b\x08")
                logger.debug(f"文件格式检查 - is_zip: {is_zip}, is_gzip: {is_gzip}")

            # 根据实际文件格式处理
            if is_zip:
                logger.debug("处理ZIP格式文件...")
                try:
                    with zipfile.ZipFile(file_path, "r") as zf:
                        # 检查文件列表
                        file_list = zf.namelist()
                        if not file_list:
                            logger.error("ZIP文件内容为空")
                            raise Exception(_("install.error.empty_zip"))

                        # 检查是否包含JDK目录结构
                        has_jdk_structure = self._check_jdk_structure(file_list)
                        if not has_jdk_structure:
                            logger.error("ZIP文件不包含有效的JDK目录结构")
                            logger.debug(f"文件列表前10个条目: {file_list[:10]}")
                            raise Exception(_("install.error.invalid_jdk_structure"))

                        # 验证ZIP文件完整性
                        logger.debug("开始验证ZIP文件完整性...")
                        bad_file = zf.testzip()
                        if bad_file:
                            logger.error(f"ZIP文件损坏，问题文件: {bad_file}")
                            raise Exception(_("install.error.zip_corrupted"))
                        logger.debug("ZIP文件完整性验证通过")

                except zipfile.BadZipFile as e:
                    logger.error(f"无效的ZIP文件: {str(e)}")
                    raise Exception(_("install.error.invalid_zip"))

            elif is_gzip:
                logger.debug("处理TAR.GZ格式文件...")
                try:
                    import tarfile

                    with tarfile.open(file_path, "r:gz") as tf:
                        # 检查文件列表
                        file_list = tf.getnames()
                        if not file_list:
                            logger.error("TAR.GZ文件内容为空")
                            raise Exception(_("install.error.empty_archive"))

                        # 检查是否包含JDK目录结构
                        has_jdk_structure = self._check_jdk_structure(file_list)
                        if not has_jdk_structure:
                            logger.error("TAR.GZ文件不包含有效的JDK目录结构")
                            logger.debug(f"文件列表前10个条目: {file_list[:10]}")
                            raise Exception(_("install.error.invalid_jdk_structure"))

                except tarfile.TarError as e:
                    logger.error(f"无效的TAR.GZ文件: {str(e)}")
                    raise Exception(_("install.error.invalid_archive"))
            else:
                logger.error(f"不支持的文件格式: {file_path}")
                raise Exception(_("install.error.unsupported_format"))

            # 保存当前选择的版本信息
            self.current_version = self.version_combo.currentData()
            if not self.current_version:
                self.current_version = self.version

            # 创建安装线程
            self.install_thread = InstallThread(file_path, self.target_dir, self.vendor)
            self.install_thread.progress.connect(self.update_install_progress)
            self.install_thread.install_finished.connect(self.on_install_complete)
            self.install_thread.finished.connect(self._on_install_thread_finished)

            # 更新进度对话框状态。下载完成时 set_complete() 已经把按钮切成
            # 「完成」，安装阶段要换回可取消状态，否则用户点「完成」会在
            # 解压还没结束时关掉窗口。
            self.progress_dialog.close_button.hide()
            self.progress_dialog.cancel_button.setText(
                _("progress.dialog.button.cancel")
            )
            self.progress_dialog.cancel_button.setEnabled(True)
            self.progress_dialog.cancel_button.show()
            self.progress_dialog.progress_bar.setRange(0, 100)
            self.progress_dialog.status_label.setText(
                _("progress.dialog.status.installing")
            )
            self.progress_dialog.detail_label.setText(
                _("progress.dialog.detail.extracting")
            )
            self.progress_dialog.progress_bar.setValue(0)

            # 启动安装线程
            self.install_thread.start()

        except Exception as e:
            logger.error(f"开始安装失败: {str(e)}")
            self.progress_dialog.status_label.setText(
                _("progress.dialog.status.install.failed")
            )
            self.progress_dialog.detail_label.setText(
                _("progress.dialog.detail.error").format(message=str(e))
            )
            self._show_close_button()

    def _on_install_thread_finished(self):
        """安装线程退出后释放对象"""
        thread = self.sender()
        if thread is self.install_thread:
            self.install_thread = None
        if thread:
            thread.deleteLater()

    def _show_close_button(self):
        """把进度对话框切成「只能关闭」状态

        取消按钮现在只负责发出 cancel_requested，不再自己 reject；
        失败收尾必须显式切到完成按钮，否则点「关闭」没有反应。
        """
        if not self.progress_dialog:
            return
        self.progress_dialog.cancel_button.hide()
        self.progress_dialog.close_button.setText(_("common.close"))
        self.progress_dialog.close_button.setEnabled(True)
        self.progress_dialog.close_button.show()

    def _check_jdk_structure(self, file_list):
        """检查是否包含JDK目录结构"""
        java_executables = [
            "/bin/java",  # Unix-like systems
            "/bin/java.exe",  # Windows
            "bin/java",  # Alternative Unix path
            "bin/java.exe",  # Alternative Windows path
            "/Contents/Home/bin/java",  # macOS
            "Contents/Home/bin/java",  # Alternative macOS path
        ]

        return any(
            any(name.lower().endswith(exe.lower()) for exe in java_executables)
            for name in file_list
        )

    def _locate_installed_jdk(self):
        """兜底：在发行商目录里找 JDK 目录

        只在安装线程没能回报路径时使用（例如取消了安装或线程提前退出）。
        """
        install_dir = self.target_dir
        if not install_dir or not os.path.exists(install_dir):
            raise Exception(_("install.status.directory_not_exist"))

        logger.debug(_("install.status.finding_jdk").format(dir=install_dir))
        vendor = getattr(self, "vendor", "") or ""
        vendor_dir_name = {
            "Oracle JDK": "oracle",
            "OpenJDK": "openjdk",
            "Eclipse Temurin (Adoptium)": "temurin",
            "Microsoft OpenJDK": "microsoft",
            "Amazon Corretto": "corretto",
            "Azul Zulu": "zulu",
        }.get(vendor, vendor.lower().replace(" ", "-"))
        vendor_dir = os.path.join(install_dir, vendor_dir_name)
        logger.debug(f"查找JDK目录: {vendor_dir}")

        if not os.path.isdir(vendor_dir):
            raise Exception(
                _("install.status.jdk_dir_not_exist").format(path=vendor_dir)
            )

        candidates = []
        for item in os.listdir(vendor_dir):
            item_path = os.path.join(vendor_dir, item)
            if not os.path.isdir(item_path):
                continue

            is_jdk = "jdk" in item.lower() or any(
                os.path.exists(p)
                for p in (
                    os.path.join(item_path, "bin", "java"),
                    os.path.join(item_path, "bin", "java.exe"),
                    os.path.join(item_path, "Contents", "Home", "bin", "java"),
                )
            )
            if is_jdk:
                candidates.append((item, os.path.getctime(item_path)))

        if not candidates:
            logger.error(f"目录内容: {os.listdir(vendor_dir)}")
            return None

        candidates.sort(key=lambda x: x[1], reverse=True)
        jdk_path = os.path.join(vendor_dir, candidates[0][0])
        if platform.system() == "Darwin" and os.path.exists(
            os.path.join(jdk_path, "Contents", "Home")
        ):
            jdk_path = os.path.join(jdk_path, "Contents", "Home")
        return jdk_path

    def on_install_complete(
        self, success, message, install_time, import_time, jdk_path=""
    ):
        """安装完成回调"""
        try:
            if success:
                # 安装线程直接回报解压出来的 JDK 目录。以前这里按 ctime 从
                # 发行商目录里挑「最新」的子目录，先装 21 再装 17 时 21 的
                # 目录时间戳可能更新，结果把 21 登记成了 17。
                if not jdk_path or not os.path.exists(jdk_path):
                    jdk_path = self._locate_installed_jdk()
                if not jdk_path:
                    raise Exception(_("install.status.jdk_not_found"))
                logger.debug(_("install.status.found_jdk").format(path=jdk_path))

                # 获取发行商信息
                vendor = self.vendor_combo.currentText()
                if not vendor:
                    vendor = _("vendor.unknown")

                # 获取导入时间
                import_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                # 使用保存的版本信息
                if not hasattr(self, "current_version") or not self.current_version:
                    self.current_version = self.version  # 使用类成员变量中保存的版本

                if not self.current_version:
                    raise Exception(_("install.error.no_version"))

                # 添加到配置
                jdk_info = {
                    "path": jdk_path,
                    "version": self.current_version,
                    "vendor": vendor,
                    "type": "downloaded",
                    "import_time": import_time,
                    "display_name": f"{vendor} JDK {self.current_version}",
                }

                logger.debug(_("log.debug.adding_jdk").format(info=jdk_info))
                # 确保添加到配置成功
                if not self.config.add_downloaded_jdk(jdk_info):
                    duplicate = self.config.find_downloaded_duplicate(
                        vendor, self.current_version
                    )
                    if duplicate:
                        raise Exception(
                            _("download.error.already_exists").format(
                                vendor=vendor,
                                version=self.current_version,
                                path=os.path.abspath(duplicate["path"]),
                            )
                        )
                    raise Exception(_("install.error.add_failed"))

                # 强制保存配置
                self.config.save()
                logger.debug(_("log.debug.config_saved"))

                # 更新进度对话框：切到完成按钮
                self.progress_dialog.status_label.setText(
                    _("progress.dialog.status.install.complete")
                )
                self.progress_dialog.detail_label.setText(
                    _("progress.dialog.detail.install.complete")
                )
                self.progress_dialog.cancel_button.hide()
                self.progress_dialog.close_button.setText(_("common.complete"))
                self.progress_dialog.close_button.setEnabled(True)
                self.progress_dialog.close_button.show()

                # 完成按钮用于关窗并再刷新一次列表
                try:
                    self.progress_dialog.close_button.clicked.disconnect()
                except Exception:
                    pass
                self.progress_dialog.close_button.clicked.connect(
                    self.on_install_dialog_complete
                )

                # 立即刷新本地管理标签页
                main_window = self.parent().parent()
                if hasattr(main_window, "local_tab"):
                    logger.debug(_("log.debug.refreshing_local"))

                    def do_refresh():
                        try:
                            # 配置在安装完成时已经写入内存并落盘，
                            # 再 load() 只会把用户未保存的改动冲掉
                            main_window.local_tab.refresh_jdk_list()
                            logger.debug(_("log.debug.refresh_complete"))

                            # 通知主窗口更新JDK菜单
                            main_window.update_jdk_menu()
                        except Exception as e:
                            logger.error(
                                _("log.error.refresh_failed").format(error=str(e))
                            )

                    # 延迟一次让配置落盘；load() 会覆盖用户尚未保存的
                    # 设置改动，重复调度两次没有必要
                    QTimer.singleShot(800, do_refresh)

            else:
                self.progress_dialog.status_label.setText(
                    _("progress.dialog.status.install.failed")
                )
                self.progress_dialog.detail_label.setText(
                    _("progress.dialog.detail.error").format(message=message)
                )
                self._show_close_button()

        except Exception as e:
            logger.error(_("log.error.install_complete_failed").format(error=str(e)))
            self.progress_dialog.status_label.setText(
                _("progress.dialog.status.install.failed")
            )
            self.progress_dialog.detail_label.setText(
                _("progress.dialog.detail.error").format(message=str(e))
            )
            self._show_close_button()

    def on_install_dialog_complete(self):
        """安装完成对话框关闭时的处理"""
        try:
            # 关闭进度对话框
            self.progress_dialog.accept()

            # 再次刷新本地管理标签页
            main_window = self.parent().parent()
            if hasattr(main_window, "local_tab"):
                logger.debug(_("log.debug.refreshing_local"))

                def do_refresh():
                    try:
                        # 配置已在安装时落盘，无需再次 load()
                        main_window.local_tab.refresh_jdk_list()
                        logger.debug(_("log.debug.refresh_complete"))

                        # 通知主窗口更新JDK菜单
                        main_window.update_jdk_menu()
                    except Exception as e:
                        logger.error(_("log.error.refresh_failed").format(error=str(e)))

                # 延迟一次让配置落盘
                QTimer.singleShot(800, do_refresh)
        except Exception as e:
            logger.error(_("log.error.dialog_complete_failed").format(error=str(e)))

    def get_vendor_name(self, jdk_path):
        """获取JDK发行商信息"""
        try:
            # 如果是从 jdk.java.net 下载的版本，直接判定为 OpenJDK
            if hasattr(self, "vendor") and self.vendor == "OpenJDK":
                return "OpenJDK"

            # 检查 release 文件
            release_file = os.path.join(jdk_path, "release")
            if os.path.exists(release_file):
                with open(release_file, "r", encoding="utf-8") as f:
                    content = f.read()
                    # 添加详细的调试日志
                    logger.debug(f"Release文件完整内容:\n{content}")

                    content = content.lower()

                    # 解析所有关键字段
                    fields = {}
                    for line in content.split("\n"):
                        if "=" in line:
                            key, value = line.split("=", 1)
                            fields[key.strip()] = value.strip().strip('"').strip("'")
                    logger.debug(f"解析到的字段: {fields}")

                    # 优先检查 IMPLEMENTOR 字段
                    if "implementor" in fields:
                        implementor = fields["implementor"]
                        logger.debug(f"IMPLEMENTOR字段值: {implementor}")

                        if "temurin" in implementor or "eclipse" in implementor:
                            return "Temurin"
                        elif "corretto" in implementor or "amazon" in implementor:
                            return "Corretto"
                        elif "zulu" in implementor or "azul" in implementor:
                            return "Zulu"
                        elif "microsoft" in implementor:
                            return "Microsoft"
                        elif "openjdk" in implementor:
                            return "OpenJDK"
                        # 如果是 Oracle Corporation，需要进一步判断
                        elif "oracle" in implementor:
                            # 检查是否存在商业版特有的字段
                            if any(
                                key
                                for key in fields.keys()
                                if "oracle" in key and key != "implementor"
                            ):
                                return "Oracle"
                            # 否则认为是 OpenJDK 的官方构建版本
                            return "OpenJDK"

                    # 如果没有找到 IMPLEMENTOR 或无法确定，检查整个文件内容
                    if "temurin" in content or "eclipse" in content:
                        return "Temurin"
                    elif "corretto" in content or "amazon" in content:
                        return "Corretto"
                    elif "zulu" in content or "azul" in content:
                        return "Zulu"
                    elif "microsoft" in content:
                        return "Microsoft"

            # 如果无法从 release 文件确定，检查路径名
            path_lower = jdk_path.lower()
            if "temurin" in path_lower or "eclipse" in path_lower:
                return "Temurin"
            elif "corretto" in path_lower or "amazon" in path_lower:
                return "Corretto"
            elif "zulu" in path_lower or "azul" in path_lower:
                return "Zulu"
            elif "microsoft" in path_lower:
                return "Microsoft"
            elif "openjdk" in path_lower:
                return "OpenJDK"

            # 如果是从 jdk.java.net 下载的，默认为 OpenJDK
            if hasattr(self, "vendor") and self.vendor == "OpenJDK":
                return "OpenJDK"

            return "未知"
        except Exception as e:
            logger.error(f"获取JDK发行商信息失败: {str(e)}")
            return "未知"

    def start_download(self):
        """开始下载"""
        if self.is_downloading:
            return

        if self.version_combo.currentIndex() < 0 or not self.version_combo.currentData():
            QMessageBox.warning(
                self, _("download.warning.title"), _("download.warning.no_version")
            )
            return

        # 如果存在旧的下载线程，只发取消；线程退出后由 finished 信号释放对象，
        # 这里 wait() 会把界面卡在网络的读超时上。
        if hasattr(self, "download_thread") and self.download_thread:
            if self.download_thread.isRunning():
                self.download_thread.cancel()
            else:
                self.download_thread.deleteLater()
            self.download_thread = None

        # 重置进度对话框
        self._close_progress_dialog()

        self.vendor = self.vendor_combo.currentText()
        self.version = self.version_combo.currentData()
        self.target_dir = self.config.get_jdk_store_path()

        # 确保目标目录存在
        os.makedirs(self.target_dir, exist_ok=True)

        # 显示进度对话框
        self.show_progress_dialog(_("progress.dialog.title"))

        # 设置下载状态
        self.is_downloading = True

        # 创建并启动下载线程
        self.download_thread = DownloadThread(
            self.downloader, self.vendor, self.version, self.target_dir
        )
        self.download_thread.progress.connect(self.update_download_progress)
        self.download_thread.download_finished.connect(self.on_download_complete)
        self.download_thread.cleanup_complete.connect(self.on_download_cleanup_complete)
        self.download_thread.finished.connect(self.on_download_thread_finished)
        self.download_thread.start()

    def on_vendor_changed(self, vendor):
        """处理发行版变更（保留已同步的在线清单，不再清缓存）"""
        self.refresh_versions()

    def on_version_changed(self, version):
        """处理版本变更"""
        version = self.version_combo.currentData()
        if version:
            version_number = version.replace("JDK ", "")
            info = self.downloader.get_version_info(
                self.vendor_combo.currentText(), version_number
            )
            if info:
                # 更新版本信息
                self.version_info_label.setText(f"""
                    <style>
                        .content-section {{
                            color: #3c4043;
                            line-height: 1.8;
                            text-align: justify;
                            margin: 15px 0;
                            font-size: 13px;
                        }}
                        .link-section {{
                            margin-top: 25px;
                            padding-top: 15px;
                            border-top: 1px solid rgba(0, 0, 0, 0.08);
                        }}
                        .link-item {{
                            margin: 12px 0;
                            display: flex;
                            align-items: center;
                            transition: all 0.2s ease;
                            padding: 8px 12px;
                            border-radius: 6px;
                        }}
                        .link-item:hover {{
                            background-color: rgba(26, 115, 232, 0.05);
                            transform: translateX(5px);
                        }}
                        .link-icon {{
                            margin-right: 12px;
                            color: #1a73e8;
                            font-size: 18px;
                            opacity: 0.9;
                        }}
                        .link-text {{
                            flex: 1;
                            color: #1a73e8;
                            font-size: 13px;
                        }}
                        a {{
                            color: #1a73e8;
                            text-decoration: none;
                            display: block;
                            width: 100%;
                        }}
                        a:hover {{
                            text-decoration: none;
                            color: #1557b0;
                        }}
                        .section-title {{
                            color: #1a73e8;
                            font-size: 14px;
                            font-weight: 600;
                            margin: 20px 0 15px 0;
                            display: flex;
                            align-items: center;
                            opacity: 0.9;
                        }}
                        .section-title::before {{
                            content: "✦";
                            margin-right: 8px;
                            color: #1a73e8;
                            font-size: 16px;
                        }}
                    </style>
                    <div class='content-section'>
                        {info}
                    </div>
                    <div class='link-section'>
                        <div class='section-title'>{_("version.info.resources")}</div>
                        <div class='link-item'>
                            <span class='link-icon'>📚</span>
                            <a href='https://docs.oracle.com/en/java/javase/{version_number}/docs/api/' target='_blank'>
                                <span class='link-text'>{_("version.info.api_doc").format(version=version_number)}</span>
                            </a>
                        </div>
                        <div class='link-item'>
                            <span class='link-icon'>📖</span>
                            <a href='https://docs.oracle.com/en/java/javase/{version_number}/specs/' target='_blank'>
                                <span class='link-text'>{_("version.info.language_spec").format(version=version_number)}</span>
                            </a>
                        </div>
                    </div>
                """)
            else:
                self.version_info_label.setText(f"""
                    <div style='color: #666666; font-style: italic; padding: 20px 0; text-align: center;'>
                        {_("version.info.not_available")}
                    </div>
                """)
        else:
            self.version_info_label.setText("")

    def refresh_versions(self):
        """刷新版本列表：先显示缓存/内置清单，再由上游同步结果自动覆盖"""
        vendor = self.vendor_combo.currentText()
        cached = self.version_cache.get_cached_versions(vendor)
        versions = cached or self.downloader.get_available_versions(vendor)
        self._render_versions(versions, preserve_selection=False)
        # 按已完成的同步结果恢复状态；同步还没回来才显示「检查中」
        self._set_version_status(self.downloader.get_version_status())
        QTimer.singleShot(0, lambda: self._update_versions_async(vendor))

    def _render_versions(self, versions, preserve_selection=True):
        """重建版本下拉框，尽量保留用户当前选择"""
        current = self.version_combo.currentData() if preserve_selection else None
        self.version_combo.blockSignals(True)
        self.version_combo.clear()
        for version in versions:
            self.version_combo.addItem(f"JDK {version}", version)
        empty = self.version_combo.count() == 0
        if empty:
            # 占位项不要触发 on_version_changed：否则离线时会把「暂无可用版本」
            # 当成版本号去查详情，白白发起一次网络请求。
            self.version_combo.addItem(_("download.error.no_version_info"))
            self.version_combo.setCurrentIndex(0)
        self.version_combo.blockSignals(False)

        if empty:
            if hasattr(self, "version_info_label"):
                self.version_info_label.setText("")
            return
        if current:
            index = self.version_combo.findData(current)
            self.version_combo.setCurrentIndex(index if index >= 0 else 0)
        else:
            self.version_combo.setCurrentIndex(0)

    def _set_version_status(self, key):
        """更新版本清单来源提示（live / offline / checking）"""
        self._version_status_key = key
        if hasattr(self, "version_source_label"):
            self.version_source_label.setText(_(f"download.version_status.{key}"))

    def on_refresh_clicked(self):
        """手动刷新：重新请求上游，完成后由 versions_updated 信号重绘"""
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText(_("common.loading"))
        self._set_version_status("checking")
        started = self.downloader.refresh_versions_from_upstream()
        if not started:
            # 已有同步在跑，等它的结果信号更新状态即可，按钮不必跟着禁用
            self._restore_refresh_button()
        # 兜底：即使同步线程异常退出、没发出信号，按钮也不能一直禁用
        QTimer.singleShot(10000, self._restore_refresh_button)

    def _restore_refresh_button(self):
        """恢复刷新按钮（幂等）"""
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText(_("download.button.refresh"))

    def on_versions_updated(self, payload):
        """上游同步完成后自动重绘——版本列表随上游发布自动更新的关键"""
        try:
            source = (
                payload.get("source", "builtin")
                if isinstance(payload, dict)
                else "builtin"
            )
            self._version_source = source
            vendor = self.vendor_combo.currentText()
            versions = self.downloader.get_available_versions(vendor)
            self._render_versions(versions, preserve_selection=True)
            # 只有在线数据才写缓存，避免离线时把完整清单覆盖成内置清单
            if source == "api":
                self.version_cache.update_cache(vendor, versions)
                self._set_version_status("live")
            else:
                self._set_version_status("offline")
        except Exception as e:
            logger.error(f"应用上游版本清单失败: {str(e)}")
            self._set_version_status("offline")
        finally:
            self._restore_refresh_button()

    def _update_versions_async(self, vendor):
        """读取当前清单并渲染；真正的网络同步由 versions_updated 信号负责"""
        try:
            versions = self.downloader.get_available_versions(vendor)
            self._render_versions(versions, preserve_selection=True)
            if self.downloader.get_version_source() == "api":
                self.version_cache.update_cache(vendor, versions)
                self._set_version_status("live")
            else:
                self._set_version_status(self.downloader.get_version_status())
        except Exception as e:
            logger.error(f"获取版本列表失败: {str(e)}")
            QMessageBox.warning(
                self,
                _("common.error"),
                _("download.error.fetch_failed").format(error=str(e)),
            )
            self._set_version_status("offline")

    def update_settings(self):
        """更新设置"""
        pass


class DownloadThread(QThread):
    """下载线程"""

    progress = pyqtSignal(int, int)  # 当前大小，总大小
    # 注意不要叫 finished：那会覆盖 QThread 自带的 finished 信号，
    # 线程退出时就没法再通知界面清理引用了。
    download_finished = pyqtSignal(bool, str)  # 成功标志，消息
    cleanup_complete = pyqtSignal()  # 清理完成信号

    def __init__(self, downloader, vendor, version, target_dir):
        super().__init__()
        self.downloader = downloader
        self.vendor = vendor
        self.version = version
        self.target_dir = target_dir
        self.is_cancelled = False
        self.current_file = None  # 当前正在写的临时文件
        self.final_file = None  # 校验通过后改成的最终文件名
        self.file_handle = None  # 文件句柄
        self.response = None  # 响应对象
        self.download_success = False  # 下载是否成功

    def run(self):
        """执行下载任务"""
        try:
            # 获取下载链接（解析过程会串行发几个请求，把取消判断透传进去，
            # 否则用户点「取消」要等解析跑完才有反应）
            download_url = self.downloader._get_download_url(
                self.vendor, self.version, cancel_check=lambda: self.is_cancelled
            )
            if self.is_cancelled:
                return  # finally 会发 cleanup_complete
            if not download_url:
                self.download_finished.emit(False, _("download.error.no_url"))
                return

            # 最终文件与临时文件分开：取消后立刻重下同一版本时，旧线程
            # finally 删掉的是自己的临时文件，不会误删新线程正在写的内容
            self.final_file = os.path.join(
                self.target_dir, f"jdk-{self.version}.zip"
            )
            self.current_file = f"{self.final_file}.{time.time_ns()}.part"

            # 创建下载请求
            self.response = requests.get(
                download_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
                },
                stream=True,
                timeout=30,
            )
            if not self.response or self.response.status_code != 200:
                status = self.response.status_code if self.response else "no response"
                logger.error(f"下载请求失败: HTTP {status} ({download_url})")
                self.download_finished.emit(
                    False, _("download.error.request_failed_status").format(status=status)
                )
                return

            # 建连期间用户可能已经点了取消
            if self.is_cancelled:
                return

            # 获取文件大小
            total_size = int(self.response.headers.get("content-length", 0))
            block_size = 1024 * 1024  # 1MB
            current_size = 0

            # 开始下载
            self.file_handle = open(self.current_file, "wb")
            for data in self.response.iter_content(block_size):
                if self.is_cancelled:
                    return

                if data:
                    current_size += len(data)
                    self.file_handle.write(data)
                    self.progress.emit(current_size, total_size)

            # 关闭文件
            self.file_handle.close()
            self.file_handle = None

            # 检查文件是否下载完整。服务端没给 content-length 时（chunked）
            # 无法按字节比对，只要求确实写入了内容。
            file_size = 0
            if os.path.exists(self.current_file):
                file_size = os.path.getsize(self.current_file)
            complete = (
                file_size == total_size if total_size > 0 else file_size > 0
            )
            if complete:
                # 校验通过后再改回最终文件名，避免中途失败留下一个
                # 看起来完整的 jdk-xx.zip
                os.replace(self.current_file, self.final_file)
                self.download_success = True
                self.download_finished.emit(True, _("download.success"))
            else:
                logger.error(
                    f"下载不完整: {file_size} 字节，预期 {total_size} 字节"
                )
                self.download_finished.emit(False, _("download.error.incomplete"))

        except requests.exceptions.ChunkedEncodingError:
            logger.error("下载传输中断（响应被提前关闭）")
            self.download_finished.emit(False, _("download.error.incomplete"))
        except Exception as e:
            logger.error(f"下载失败: {str(e)}")
            self.download_finished.emit(False, _("download.error.failed").format(error=str(e)))

        finally:
            self.close_handles()
            if (
                not self.download_success
                and self.current_file
                and os.path.exists(self.current_file)
            ):
                try:
                    os.remove(self.current_file)
                except Exception as e:
                    logger.error(f"清理未完成的下载文件失败: {str(e)}")
            # 取消时由本线程发信号通知界面收尾；不在这里发的话，界面会一直
            # 停在「正在取消」，因为取消分支不会走到 download_finished。
            if self.is_cancelled:
                self.cleanup_complete.emit()

    def cancel(self):
        """取消下载

        只置取消标志，句柄关闭和文件删除都交给下载线程的 finally 处理。
        原先在这里直接关闭 response / 文件句柄，再 quit() + wait() 等线程退出，
        会让界面卡在 iter_content 的读超时上（最长 30 秒），并且和线程争用同一
        个文件句柄。
        """
        self.is_cancelled = True

    def close_handles(self):
        """关闭文件句柄和响应对象"""
        try:
            # 关闭文件句柄
            if self.file_handle:
                try:
                    self.file_handle.close()
                except Exception as e:
                    logger.error(
                        _("log.error.close_handle_failed").format(error=str(e))
                    )
                self.file_handle = None

            # 关闭响应对象
            if self.response:
                try:
                    self.response.close()
                except Exception as e:
                    logger.error(
                        _("log.error.close_response_failed").format(error=str(e))
                    )
                self.response = None

        except Exception as e:
            logger.error(f"关闭句柄失败: {str(e)}")


class InstallThread(QThread):
    """安装线程"""

    progress = pyqtSignal(int, int)  # 当前文件数，总文件数
    # 同样不要用 finished：会覆盖 QThread 自带的退出信号
    install_finished = pyqtSignal(bool, str, str, str, str)  # 成功标志，消息，安装时间，导入时间，JDK 路径

    def __init__(self, file_path, target_dir, vendor):
        super().__init__()
        self.file_path = file_path
        self.target_dir = target_dir
        self.vendor = vendor
        self.is_cancelled = False
        self.jdk_path = ""  # 解压出来的 JDK 目录，供界面登记使用

    @staticmethod
    def _is_safe_member(name, target_dir):
        """压缩包条目必须落在目标目录内，防止 ../ 路径穿越"""
        target = os.path.abspath(target_dir)
        path = os.path.abspath(os.path.join(target, name))
        return path == target or path.startswith(target + os.sep)

    def run(self):
        try:
            start_time = QDateTime.currentDateTime()

            # 获取发行商目录名
            vendor_dir_name = {
                "Oracle JDK": "oracle",
                "OpenJDK": "openjdk",
                "Eclipse Temurin (Adoptium)": "temurin",
                "Microsoft OpenJDK": "microsoft",
                "Amazon Corretto": "corretto",
                "Azul Zulu": "zulu",
            }.get(self.vendor, self.vendor.lower().replace(" ", "-"))

            # 构建完整的目录路径：jdk/vendor_dir_name
            vendor_dir = os.path.join(self.target_dir, vendor_dir_name)
            os.makedirs(vendor_dir, exist_ok=True)

            # 检查文件格式
            with open(self.file_path, "rb") as f:
                magic_bytes = f.read(4)
                is_zip = magic_bytes.startswith(b"PK\x03\x04")
                is_gzip = magic_bytes.startswith(b"\x1f\x8b\x08")
                logger.debug(
                    f"InstallThread - 文件格式检查 - is_zip: {is_zip}, is_gzip: {is_gzip}"
                )

            if is_zip:
                # 处理ZIP文件
                with zipfile.ZipFile(self.file_path, "r") as zf:
                    file_list = zf.namelist()
                    if not file_list:
                        raise Exception(_("install.error.empty_zip"))
                    total_files = len(file_list)

                    # 获取根目录名称
                    root_dir = file_list[0].split("/")[0]

                    # 解压所有文件
                    for index, member in enumerate(file_list, 1):
                        if self.is_cancelled:
                            return

                        if not self._is_safe_member(member, vendor_dir):
                            logger.warning(f"跳过可疑压缩条目: {member}")
                            continue

                        # 解压到发行商目录下
                        zf.extract(member, vendor_dir)
                        # 两万多个条目逐个发信号会淹没主线程，按 50 个一批
                        if index % 50 == 0 or index == total_files:
                            self.progress.emit(index, total_files)

            elif is_gzip:
                # 处理TAR.GZ文件
                import tarfile

                with tarfile.open(self.file_path, "r:gz") as tf:
                    file_list = tf.getmembers()
                    if not file_list:
                        raise Exception(_("install.error.empty_zip"))
                    total_files = len(file_list)

                    # 获取根目录名称
                    root_dir = file_list[0].name.split("/")[0]

                    # 解压所有文件
                    for index, member in enumerate(file_list, 1):
                        if self.is_cancelled:
                            return

                        if not self._is_safe_member(member.name, vendor_dir):
                            logger.warning(f"跳过可疑压缩条目: {member.name}")
                            continue

                        # 解压到发行商目录下；filter="data" 会拒绝绝对路径、
                        # 越界链接和设备文件（Python 3.11.4+）
                        try:
                            tf.extract(member, vendor_dir, filter="data")
                        except TypeError:
                            tf.extract(member, vendor_dir)
                        if index % 50 == 0 or index == total_files:
                            self.progress.emit(index, total_files)
            else:
                raise Exception(_("install.error.unsupported_format"))

            # 记录解压出来的 JDK 目录，交给界面登记，避免再按时间戳猜
            jdk_path = os.path.join(vendor_dir, root_dir)
            if platform.system() == "Darwin" and os.path.exists(
                os.path.join(jdk_path, "Contents", "Home")
            ):
                jdk_path = os.path.join(jdk_path, "Contents", "Home")
            self.jdk_path = jdk_path if os.path.isdir(jdk_path) else ""

            # 计算安装时间
            install_time = start_time.msecsTo(QDateTime.currentDateTime()) / 1000.0
            install_time_str = _("install.time.seconds").format(
                seconds=f"{install_time:.1f}"
            )
            import_time = QDateTime.currentDateTime().toString("yyyy-MM-dd HH:mm:ss")

            # 删除安装包
            try:
                os.remove(self.file_path)
                logger.debug("安装包删除成功")
            except Exception as e:
                logger.error(f"删除安装包失败: {str(e)}")

            self.install_finished.emit(
                True,
                _("install.status.success"),
                install_time_str,
                import_time,
                self.jdk_path,
            )

        except Exception as e:
            logger.error(f"安装失败: {str(e)}")
            self.install_finished.emit(False, str(e), "", "", "")

    def cancel(self):
        self.is_cancelled = True
