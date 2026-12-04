"""PySide6 UI page for Veo 3 Flow Studio (multi-account Google Flow video farming & 1080p download)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from auth.veo_flow_auth import (
    VEO_FLOW_MODELS,
    VEO_FLOW_START_URL,
    VeoFlowAccount,
    VeoFlowAccountStore,
    account_uses_saved_profile,
    check_single_veo_flow_account,
    launch_manual_login_browser,
    profile_has_saved_session,
)
from auth.veo_flow_generation import (
    VeoFlowBatchRunnerThread,
    VeoFlowSettings,
    parse_prompt_lines,
    scan_completed_prompt_ids,
)
from models.settings_model import AppSettings


SUPPORTED_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})


class AddVeoFlowAccountDialog(QDialog):
    """Dialog to create a new Chrome-profile-backed Veo 3 (Google Flow) account."""

    def __init__(self, default_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("➕ Thêm Tài Khoản Veo 3 (Google Flow)")
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        hint = QLabel(
            "💡 Sau khi tạo tài khoản, bấm '🌐 Mở Chrome đăng nhập' để đăng nhập Google trực tiếp "
            "trên trang flow.google.com (tránh bị Google chặn WebDriver). "
            "Hoặc bạn có thể dùng '+ Dán cookie' / '📄 File Cookie (.txt)'."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #475569; font-size: 12px; background: #f1f5f9; padding: 8px; border-radius: 6px;")
        layout.addWidget(hint)

        form = QFormLayout()
        self.name_edit = QLineEdit(default_name)
        self.name_edit.setPlaceholderText("Ví dụ: Veo 1, Veo 2...")
        self.name_edit.setMinimumHeight(32)

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("(Tùy chọn) Ghi chú Gmail tài khoản...")
        self.email_edit.setMinimumHeight(32)

        form.addRow("Tên tài khoản:", self.name_edit)
        form.addRow("Email Google:", self.email_edit)
        layout.addLayout(form)

        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btn_box.button(QDialogButtonBox.Ok).setText("✔ Tạo tài khoản")
        btn_box.button(QDialogButtonBox.Cancel).setText("Hủy")
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def get_data(self) -> tuple[str, str]:
        return self.name_edit.text().strip(), self.email_edit.text().strip()


class VeoFlowPasteCookieDialog(QDialog):
    """Dialog to paste JSON / Netscape / Header cookie string for a Google Flow account."""

    def __init__(self, default_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("➕ Dán Cookie Tài Khoản Veo 3 (Google Flow)")
        self.setMinimumWidth(560)
        self.setMinimumHeight(420)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        hint = QLabel(
            "📋 Hướng dẫn: Đăng nhập vào Google Flow (flow.google.com) trên trình duyệt, "
            "dùng extension (Cookie-Editor, J2Team…) xuất tất cả cookie (bao gồm cả .google.com và flow.google.com) "
            "dạng JSON rồi dán vào bên dưới."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #475569; font-size: 12px; background: #f1f5f9; padding: 8px; border-radius: 6px;")
        layout.addWidget(hint)

        form = QFormLayout()
        self.name_edit = QLineEdit(default_name)
        self.name_edit.setMinimumHeight(32)

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("(Tùy chọn) Nhập email hoặc để trống để tự quét...")
        self.email_edit.setMinimumHeight(32)

        form.addRow("Tên hiển thị:", self.name_edit)
        form.addRow("Email tài khoản:", self.email_edit)
        layout.addLayout(form)

        layout.addWidget(QLabel("Dán nội dung Cookie (JSON / Netscape / Header):"))
        self.cookie_text = QPlainTextEdit()
        self.cookie_text.setPlaceholderText('[\n  {"name": "__Secure-1PSID", "value": "...", "domain": ".google.com"}\n]')
        self.cookie_text.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 12px; border: 1.5px solid #cbd5e1; border-radius: 6px;"
        )
        layout.addWidget(self.cookie_text)

        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btn_box.button(QDialogButtonBox.Ok).setText("✔ Thêm tài khoản")
        btn_box.button(QDialogButtonBox.Cancel).setText("Hủy")
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def get_data(self) -> tuple[str, str, str]:
        return (
            self.cookie_text.toPlainText().strip(),
            self.name_edit.text().strip(),
            self.email_edit.text().strip(),
        )


class VeoFlowEditEmailDialog(QDialog):
    """Dialog to edit the email label for an existing Veo 3 account."""

    def __init__(self, current_name: str, current_email: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("✉ Cập Nhật Email Tài Khoản Veo 3")
        self.setMinimumWidth(400)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.addWidget(QLabel(f"Cập nhật địa chỉ Email cho tài khoản: <b>{current_name}</b>"))
        self.email_edit = QLineEdit(current_email)
        self.email_edit.setPlaceholderText("example@gmail.com")
        self.email_edit.setMinimumHeight(34)
        layout.addWidget(self.email_edit)

        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btn_box.button(QDialogButtonBox.Ok).setText("Lưu Email")
        btn_box.button(QDialogButtonBox.Cancel).setText("Hủy")
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def get_email(self) -> str:
        return self.email_edit.text().strip()


class VeoFlowInspectCookieDialog(QDialog):
    """Inspect parsed cookies (masked) or Chrome Profile session path for an account."""

    def __init__(self, account: VeoFlowAccount, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"🔑 Đối Chiếu Cookie / Profile — {account.name}")
        self.setMinimumWidth(640)
        self.setMinimumHeight(460)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        info = QLabel(
            f"<b>Tài khoản:</b> {account.name} &nbsp;|&nbsp; "
            f"<b>Email:</b> {account.email or 'Chưa xác định'} &nbsp;|&nbsp; "
            f"<b>Kiểu:</b> {account.auth_mode_label}<br>"
            f"<b>Profile:</b> {account.profile_dir or '—'}<br>"
            f"<b>Trạng thái:</b> {account.status_display}"
        )
        info.setWordWrap(True)
        info.setStyleSheet("background: #f8fafc; border: 1px solid #cbd5e1; padding: 10px; border-radius: 6px;")
        layout.addWidget(info)

        detail_view = QPlainTextEdit()
        detail_view.setReadOnly(True)
        detail_view.setStyleSheet("font-family: Consolas, monospace; font-size: 11px;")

        lines = []
        if account_uses_saved_profile(account):
            has_sess = profile_has_saved_session(account.profile_dir)
            lines.append(
                "✔ Tài khoản này đang ưu tiên dùng Chrome Profile đã đăng nhập.\n"
                f"Trạng thái file session trên ổ đĩa: {'Đã có cookie Chrome' if has_sess else 'Chưa đăng nhập'}.\n"
                "(Mọi cookie JSON cũ bên dưới nếu còn sẽ được tự động bỏ qua khi chạy/kiểm tra.)\n"
            )
        for idx, c in enumerate(account.cookies, 1):
            val = str(c.get("value", ""))
            masked = val if len(val) <= 24 else val[:16] + "..."
            lines.append(
                f"[{idx}] Name: {c.get('name', '')} | Domain: {c.get('domain', '')} | "
                f"Path: {c.get('path', '/')} | Expiry: {c.get('expiry', 'Session')}\n"
                f"    Value: {masked}\n"
            )
        if not lines:
            lines.append("Chưa có cookie hoặc phiên Chrome Profile.")
        detail_view.setPlainText("\n".join(lines))
        layout.addWidget(detail_view)

        btn_box = QDialogButtonBox(QDialogButtonBox.Close)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)


class VeoFlowAccountCheckerThread(QThread):
    """Background checker for Veo 3 accounts."""

    account_checked = Signal(str, bool, str, str, str)  # account_id, is_active, msg, time_str, detected_email
    all_finished = Signal(int, int)

    def __init__(
        self,
        accounts: list[VeoFlowAccount],
        *,
        headless: bool = True,
        start_url: str = VEO_FLOW_START_URL,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.accounts = list(accounts)
        self.headless = bool(headless)
        self.start_url = start_url or VEO_FLOW_START_URL
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def run(self) -> None:
        active_count = 0
        now_str = time.strftime("%d/%m %H:%M")
        for acc in self.accounts:
            if self._stopped:
                break
            try:
                ok, detected_email, msg = check_single_veo_flow_account(
                    acc,
                    headless=self.headless,
                    start_url=self.start_url,
                )
            except Exception as exc:
                ok, detected_email, msg = False, "", f"Lỗi: {exc}"
            if ok:
                active_count += 1
            self.account_checked.emit(acc.account_id, ok, msg, now_str, detected_email or "")
        self.all_finished.emit(active_count, len(self.accounts))


class VeoFlowManualLoginThread(QThread):
    """Monitors manual Chrome browser opened for Google login and notifies on close."""

    login_finished = Signal(str, bool, str)  # account_id, has_session, message

    def __init__(self, account: VeoFlowAccount, start_url: str = VEO_FLOW_START_URL, parent=None) -> None:
        super().__init__(parent)
        self.account = account
        self.start_url = start_url or VEO_FLOW_START_URL
        self._proc = None
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def run(self) -> None:
        try:
            self._proc = launch_manual_login_browser(self.account.profile_dir, self.start_url)
            while not self._stopped and self._proc.poll() is None:
                time.sleep(0.5)
            has_sess = profile_has_saved_session(self.account.profile_dir)
            if has_sess:
                self.login_finished.emit(
                    self.account.account_id,
                    True,
                    "Đã lưu phiên Chrome Google Flow (bấm Kiểm tra để xác nhận email).",
                )
            else:
                self.login_finished.emit(
                    self.account.account_id,
                    False,
                    "Chưa thấy phiên đăng nhập được lưu trong Chrome Profile.",
                )
        except Exception as exc:
            self.login_finished.emit(self.account.account_id, False, f"Lỗi mở Chrome: {exc}")


class VeoFlowStudioPage(QWidget):
    """Veo 3 Flow Studio page mirroring Muse AI Studio's batch workflow."""

    settings_changed = Signal()

    def __init__(
        self,
        settings: AppSettings,
        parent=None,
        account_store: VeoFlowAccountStore | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.account_store = account_store or VeoFlowAccountStore()

        self._active_runner: VeoFlowBatchRunnerThread | None = None
        self._active_checker: VeoFlowAccountCheckerThread | None = None
        self._login_threads: dict[str, VeoFlowManualLoginThread] = {}
        self._refreshing = False

        self._build_ui()
        self._reload_accounts_table()
        self._update_mode_ui()

    @property
    def busy(self) -> bool:
        return (
            (self._active_runner is not None and self._active_runner.isRunning())
            or (self._active_checker is not None and self._active_checker.isRunning())
            or any(t.isRunning() for t in self._login_threads.values())
        )

    def shutdown(self) -> None:
        if self._active_runner and self._active_runner.isRunning():
            self._active_runner.stop()
            self._active_runner.wait(3000)
        if self._active_checker and self._active_checker.isRunning():
            self._active_checker.stop()
            self._active_checker.wait(3000)
        for t in list(self._login_threads.values()):
            if t.isRunning():
                t.stop()
                t.wait(2000)
        self._login_threads.clear()

    def _build_ui(self) -> None:
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer_layout.addWidget(scroll)

        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        scroll.setWidget(content)

        title = QLabel("🎥 Veo 3 Flow Studio — Farm Video Google Flow (Tải Tự Động 1080p)")
        title.setObjectName("pageTitle")
        root.addWidget(title)

        notice = QLabel(
            "💡 Thêm nhiều tài khoản Google Flow (Chrome Profile hoặc dán Cookie), nhập danh sách prompt mỗi dòng 1 prompt "
            "(hoặc nhập file .txt), chọn model Veo 3.1 / Veo 3 và farm song song tự động tải video chuẩn 1080p."
        )
        notice.setWordWrap(True)
        notice.setObjectName("notice")
        root.addWidget(notice)

        # =========================================================================
        # 1. TOOLBAR QUẢN LÝ TÀI KHOẢN VEO 3
        # =========================================================================
        toolbar_box = QGroupBox("🌐 Quản lý Tài khoản Veo 3 (Google Flow)")
        toolbar_vbox = QVBoxLayout(toolbar_box)
        toolbar_vbox.setContentsMargins(10, 8, 10, 10)
        toolbar_vbox.setSpacing(8)

        hint_label = QLabel(
            "Tài khoản đang XEM (dùng cho Đăng nhập / Kiểm tra / Email / Xoá — tài khoản chạy batch = các ô ☑ trong bảng dưới)"
        )
        hint_label.setStyleSheet("color: #475569; font-size: 12px; font-weight: 500;")
        toolbar_vbox.addWidget(hint_label)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.viewing_account_combo = QComboBox()
        self.viewing_account_combo.setMinimumHeight(32)
        self.viewing_account_combo.setMinimumWidth(260)
        self.viewing_account_combo.currentIndexChanged.connect(self._on_viewing_account_changed)
        row1.addWidget(self.viewing_account_combo)

        self.viewing_status_label = QLabel("⚪ Chưa kiểm tra")
        self.viewing_status_label.setStyleSheet("font-weight: 600; color: #0284c7; padding: 0 4px;")
        row1.addWidget(self.viewing_status_label)

        self.btn_add_account = QPushButton("➕ Thêm TK")
        self.btn_add_account.setMinimumHeight(32)
        self.btn_add_account.setStyleSheet("background: #2563eb; color: #ffffff; font-weight: 600; padding: 0 10px;")
        self.btn_add_account.clicked.connect(self._open_add_account_dialog)
        row1.addWidget(self.btn_add_account)

        self.btn_open_browser = QPushButton("🌐 Mở Chrome đăng nhập")
        self.btn_open_browser.setMinimumHeight(32)
        self.btn_open_browser.setStyleSheet("background: #0284c7; color: #ffffff; font-weight: 600; padding: 0 10px;")
        self.btn_open_browser.clicked.connect(self._open_browser_for_current_account)
        row1.addWidget(self.btn_open_browser)

        self.btn_check_account = QPushButton("Kiểm tra")
        self.btn_check_account.setMinimumHeight(32)
        self.btn_check_account.clicked.connect(self._check_current_account)
        row1.addWidget(self.btn_check_account)

        self.btn_check_all = QPushButton("Kiểm tra tất cả")
        self.btn_check_all.setMinimumHeight(32)
        self.btn_check_all.clicked.connect(self._check_all_accounts)
        row1.addWidget(self.btn_check_all)

        self.headless_check = QCheckBox("🔒 Chạy ẩn")
        self.headless_check.setStyleSheet("font-weight: 600; color: #1e293b; padding-left: 4px;")
        self.headless_check.setChecked(bool(getattr(self.settings, "veo_flow_headless", False)))
        self.headless_check.toggled.connect(self._save_settings)
        row1.addWidget(self.headless_check)
        row1.addStretch()
        toolbar_vbox.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.btn_cookie_files = QPushButton("📄 File Cookie (.txt)")
        self.btn_cookie_files.setMinimumHeight(30)
        self.btn_cookie_files.clicked.connect(self._import_cookie_files)
        row2.addWidget(self.btn_cookie_files)

        self.btn_cookie_folder = QPushButton("📁 Thư mục Cookie")
        self.btn_cookie_folder.setMinimumHeight(30)
        self.btn_cookie_folder.clicked.connect(self._import_cookie_folder)
        row2.addWidget(self.btn_cookie_folder)

        self.btn_paste_cookie = QPushButton("+ Dán cookie")
        self.btn_paste_cookie.setMinimumHeight(30)
        self.btn_paste_cookie.clicked.connect(self._open_paste_cookie_dialog)
        row2.addWidget(self.btn_paste_cookie)

        self.btn_edit_email = QPushButton("✉ Email")
        self.btn_edit_email.setMinimumHeight(30)
        self.btn_edit_email.clicked.connect(self._open_edit_email_dialog)
        row2.addWidget(self.btn_edit_email)

        self.btn_compare_cookie = QPushButton("🔑 Đối chiếu cookie")
        self.btn_compare_cookie.setMinimumHeight(30)
        self.btn_compare_cookie.clicked.connect(self._open_compare_cookie_dialog)
        row2.addWidget(self.btn_compare_cookie)

        self.btn_delete_account = QPushButton("Xoá")
        self.btn_delete_account.setMinimumHeight(30)
        self.btn_delete_account.setStyleSheet(
            "QPushButton { background: #fee2e2; border: 1px solid #f87171; color: #991b1b; font-weight: 600; } "
            "QPushButton:hover { background: #fecaca; }"
        )
        self.btn_delete_account.clicked.connect(self._delete_current_account)
        row2.addWidget(self.btn_delete_account)

        self.btn_delete_all = QPushButton("🗑 Xoá tất cả TK")
        self.btn_delete_all.setMinimumHeight(30)
        self.btn_delete_all.clicked.connect(self._delete_all_accounts)
        row2.addWidget(self.btn_delete_all)
        row2.addStretch()
        toolbar_vbox.addLayout(row2)
        root.addWidget(toolbar_box)

        # =========================================================================
        # 2. BẢNG DANH SÁCH TÀI KHOẢN SẴN SÀNG
        # =========================================================================
        accounts_card = QGroupBox("👥 Danh Sách Tài Khoản Sẵn Sàng (Tick các tài khoản muốn farm)")
        accounts_vbox = QVBoxLayout(accounts_card)
        accounts_vbox.setSpacing(8)

        cfg_row = QHBoxLayout()
        cfg_row.setSpacing(12)
        lbl_conc = QLabel("⚡ Chạy cùng lúc:")
        lbl_conc.setStyleSheet("font-weight: 700; color: #1e293b; font-size: 13px;")
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 20)
        self.concurrency_spin.setValue(int(getattr(self.settings, "veo_flow_concurrency", 1) or 1))
        self.concurrency_spin.setMinimumHeight(32)
        self.concurrency_spin.setMinimumWidth(60)
        self.concurrency_spin.valueChanged.connect(self._save_settings)

        lbl_conc_desc = QLabel("TK song song.")
        lbl_conc_desc.setStyleSheet("color: #475569; font-size: 12px;")

        lbl_pipe = QLabel("📨 Gửi liên tục/TK:")
        lbl_pipe.setStyleSheet("font-weight: 700; color: #1e293b; font-size: 13px; padding-left: 6px;")
        self.pipeline_spin = QSpinBox()
        self.pipeline_spin.setRange(1, 10)
        self.pipeline_spin.setValue(int(getattr(self.settings, "veo_flow_pipeline_size", 5) or 5))
        self.pipeline_spin.setMinimumHeight(32)
        self.pipeline_spin.setMinimumWidth(56)
        self.pipeline_spin.setToolTip(
            "Gửi liên tục N prompt cùng lúc trên mỗi tài khoản; cứ xong 1 video sẽ tự chuột phải tải về và gửi prompt tiếp theo ngay."
        )
        self.pipeline_spin.valueChanged.connect(self._save_settings)
        lbl_pipe_desc = QLabel("prompt/luồng")
        lbl_pipe_desc.setStyleSheet("color: #475569; font-size: 12px;")
        lbl_pipe_desc.setToolTip(self.pipeline_spin.toolTip())

        self.btn_select_all = QPushButton("☑ Chọn tất cả")
        self.btn_select_all.setMinimumHeight(30)
        self.btn_select_all.clicked.connect(lambda: self._set_all_enabled(True))

        self.btn_deselect_all = QPushButton("☐ Bỏ chọn tất cả")
        self.btn_deselect_all.setMinimumHeight(30)
        self.btn_deselect_all.clicked.connect(lambda: self._set_all_enabled(False))

        cfg_row.addWidget(lbl_conc)
        cfg_row.addWidget(self.concurrency_spin)
        cfg_row.addWidget(lbl_conc_desc)
        cfg_row.addWidget(lbl_pipe)
        cfg_row.addWidget(self.pipeline_spin)
        cfg_row.addWidget(lbl_pipe_desc)
        cfg_row.addStretch()
        cfg_row.addWidget(self.btn_select_all)
        cfg_row.addWidget(self.btn_deselect_all)
        accounts_vbox.addLayout(cfg_row)

        self.accounts_table = QTableWidget()
        self.accounts_table.setColumnCount(6)
        self.accounts_table.setHorizontalHeaderLabels([
            "☑ Chạy",
            "Tài khoản",
            "Email ▸ Copy tất cả",
            "Đăng nhập",
            "Trạng thái",
            "Video đã tạo",
        ])
        self.accounts_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.accounts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.accounts_table.setMinimumHeight(150)
        self.accounts_table.setMaximumHeight(230)
        self.accounts_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.accounts_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.accounts_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.accounts_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.accounts_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.accounts_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.accounts_table.horizontalHeader().sectionClicked.connect(self._on_header_section_clicked)
        self.accounts_table.itemClicked.connect(self._on_table_row_clicked)
        self.accounts_table.itemChanged.connect(self._on_table_item_changed)
        accounts_vbox.addWidget(self.accounts_table)
        root.addWidget(accounts_card)

        # =========================================================================
        # 3. CÀI ĐẶT VEO 3 (GOOGLE FLOW) & THƯ MỤC XUẤT
        # =========================================================================
        cfg_box = QGroupBox("⚙️ Cài Đặt Veo 3 (Google Flow) & Đầu Ra")
        cfg_grid = QGridLayout(cfg_box)
        cfg_grid.setVerticalSpacing(10)
        cfg_grid.setHorizontalSpacing(10)

        self.url_edit = QLineEdit(getattr(self.settings, "veo_flow_start_url", "") or VEO_FLOW_START_URL)
        self.url_edit.setMinimumHeight(34)
        self.url_edit.editingFinished.connect(self._save_settings)
        cfg_grid.addWidget(QLabel("FLOW_URL:"), 0, 0)
        cfg_grid.addWidget(self.url_edit, 0, 1, 1, 5)

        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        for m in VEO_FLOW_MODELS:
            self.model_combo.addItem(m)
        saved_model = getattr(self.settings, "veo_flow_model", "") or VEO_FLOW_MODELS[0]
        if self.model_combo.findText(saved_model) < 0:
            self.model_combo.addItem(saved_model)
        self.model_combo.setCurrentText(saved_model)
        self.model_combo.setMinimumHeight(34)
        self.model_combo.currentTextChanged.connect(lambda _t: self._save_settings())
        cfg_grid.addWidget(QLabel("🤖 Model:"), 1, 0)
        cfg_grid.addWidget(self.model_combo, 1, 1, 1, 2)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Thành phần (Text-to-Video)", "ingredients")
        self.mode_combo.addItem("Khung hình (Image-to-Video)", "frames")
        saved_mode = getattr(self.settings, "veo_flow_mode", "ingredients") or "ingredients"
        idx_mode = self.mode_combo.findData(saved_mode)
        if idx_mode >= 0:
            self.mode_combo.setCurrentIndex(idx_mode)
        self.mode_combo.setMinimumHeight(34)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        cfg_grid.addWidget(QLabel("🎬 Chế độ:"), 1, 3)
        cfg_grid.addWidget(self.mode_combo, 1, 4, 1, 2)

        self.aspect_ratio_combo = QComboBox()
        self.aspect_ratio_combo.addItems(["16:9", "9:16"])
        saved_ar = getattr(self.settings, "veo_flow_aspect_ratio", "16:9") or "16:9"
        if self.aspect_ratio_combo.findText(saved_ar) >= 0:
            self.aspect_ratio_combo.setCurrentText(saved_ar)
        self.aspect_ratio_combo.setMinimumHeight(34)
        self.aspect_ratio_combo.currentTextChanged.connect(lambda _t: self._save_settings())
        cfg_grid.addWidget(QLabel("📐 Tỷ lệ:"), 2, 0)
        cfg_grid.addWidget(self.aspect_ratio_combo, 2, 1)

        self.duration_combo = QComboBox()
        self.duration_combo.addItems(["8 giây", "6 giây", "4 giây"])
        saved_dur = getattr(self.settings, "veo_flow_duration", "8 giây") or "8 giây"
        if self.duration_combo.findText(saved_dur) >= 0:
            self.duration_combo.setCurrentText(saved_dur)
        self.duration_combo.setMinimumHeight(34)
        self.duration_combo.currentTextChanged.connect(lambda _t: self._save_settings())
        cfg_grid.addWidget(QLabel("⏱ Độ dài:"), 2, 2)
        cfg_grid.addWidget(self.duration_combo, 2, 3)

        self.outputs_combo = QComboBox()
        for cnt in (1, 2, 3, 4):
            self.outputs_combo.addItem(f"x{cnt}", cnt)
        saved_out_cnt = int(getattr(self.settings, "veo_flow_outputs_per_prompt", 1) or 1)
        idx_out = self.outputs_combo.findData(saved_out_cnt)
        if idx_out >= 0:
            self.outputs_combo.setCurrentIndex(idx_out)
        self.outputs_combo.setMinimumHeight(34)
        self.outputs_combo.currentIndexChanged.connect(lambda _i: self._save_settings())
        cfg_grid.addWidget(QLabel("🔢 Số lượng:"), 2, 4)
        cfg_grid.addWidget(self.outputs_combo, 2, 5)

        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(["1080p", "720p"])
        saved_res = getattr(self.settings, "veo_flow_resolution", "1080p") or "1080p"
        if self.resolution_combo.findText(saved_res) >= 0:
            self.resolution_combo.setCurrentText(saved_res)
        self.resolution_combo.setMinimumHeight(34)
        self.resolution_combo.currentTextChanged.connect(lambda _t: self._save_settings())
        cfg_grid.addWidget(QLabel("📺 Tải về:"), 3, 0)
        cfg_grid.addWidget(self.resolution_combo, 3, 1)

        self.ensure_1080p_check = QCheckBox("Chuẩn hóa 1080p bằng FFmpeg nếu web trả 720p")
        self.ensure_1080p_check.setChecked(bool(getattr(self.settings, "veo_flow_ensure_1080p_ffmpeg", True)))
        self.ensure_1080p_check.toggled.connect(lambda _c: self._save_settings())
        cfg_grid.addWidget(self.ensure_1080p_check, 3, 2, 1, 4)

        self.image_folder_label = QLabel("Thư mục ảnh (tùy chọn):")
        self.image_folder = QLineEdit(getattr(self.settings, "veo_flow_last_image_folder", "") or "")
        self.image_folder.setMinimumHeight(34)
        self.image_folder.setPlaceholderText("Chỉ dùng khi chọn Chế độ = Khung hình (Image-to-Video)...")
        self.image_folder.editingFinished.connect(self._save_settings)
        self.choose_images_btn = QPushButton("📂 Chọn ảnh")
        self.choose_images_btn.setMinimumHeight(34)
        self.choose_images_btn.clicked.connect(self._choose_image_folder)
        self.image_count_label = QLabel("Chưa chọn ảnh")
        self.image_count_label.setStyleSheet("color: #2563eb; font-weight: 600;")
        cfg_grid.addWidget(self.image_folder_label, 4, 0)
        cfg_grid.addWidget(self.image_folder, 4, 1, 1, 3)
        cfg_grid.addWidget(self.choose_images_btn, 4, 4)
        cfg_grid.addWidget(self.image_count_label, 4, 5)

        default_out = (
            getattr(self.settings, "veo_flow_last_output_folder", "")
            or getattr(self.settings, "last_output_folder", "")
            or str(Path.home() / "Videos")
        )
        self.output_folder = QLineEdit(default_out)
        self.output_folder.setMinimumHeight(34)
        self.output_folder.editingFinished.connect(self._save_settings)
        choose_output = QPushButton("📁 Chọn thư mục lưu")
        choose_output.setMinimumHeight(34)
        choose_output.clicked.connect(self._choose_output_folder)
        cfg_grid.addWidget(QLabel("Thư mục output:"), 5, 0)
        cfg_grid.addWidget(self.output_folder, 5, 1, 1, 4)
        cfg_grid.addWidget(choose_output, 5, 5)
        root.addWidget(cfg_box)

        # =========================================================================
        # 4. DANH SÁCH PROMPT (MỖI DÒNG 1 PROMPT - GIỐNG MUSE AI STUDIO)
        # =========================================================================
        prompt_card = QGroupBox("Prompt (mỗi dòng 1 prompt)")
        prompt_vbox = QVBoxLayout(prompt_card)
        prompt_vbox.setSpacing(10)

        top_prompt_bar = QHBoxLayout()
        top_prompt_bar.setSpacing(10)
        self.btn_import_txt = QPushButton("📁 NHẬP FILE .TXT")
        self.btn_import_txt.setMinimumHeight(36)
        self.btn_import_txt.setStyleSheet(
            "QPushButton { background: #1d4ed8; color: #ffffff; font-weight: 800; font-size: 13px; "
            "border: none; border-radius: 6px; padding: 6px 16px; } "
            "QPushButton:hover { background: #1e40af; }"
        )
        self.btn_import_txt.clicked.connect(self._import_prompts_file)
        top_prompt_bar.addWidget(self.btn_import_txt)

        self.btn_clear_prompts = QPushButton("🗑 Xóa prompt")
        self.btn_clear_prompts.setMinimumHeight(36)
        self.btn_clear_prompts.clicked.connect(lambda: self.prompt.clear())
        top_prompt_bar.addWidget(self.btn_clear_prompts)

        self.badge_total = QLabel("📋 Tổng 0")
        self.badge_total.setStyleSheet(
            "background: #f8fafc; color: #1e293b; border: 1.5px solid #cbd5e1; border-radius: 6px; "
            "padding: 5px 12px; font-weight: 800; font-size: 13px;"
        )
        self.badge_done = QLabel("✔ Done 0")
        self.badge_done.setStyleSheet(
            "background: #ecfdf5; color: #047857; border: 1.5px solid #a7f3d0; border-radius: 6px; "
            "padding: 5px 12px; font-weight: 800; font-size: 13px;"
        )
        self.badge_error = QLabel("✖ Lỗi 0")
        self.badge_error.setStyleSheet(
            "background: #fef2f2; color: #b91c1c; border: 1.5px solid #fecaca; border-radius: 6px; "
            "padding: 5px 12px; font-weight: 800; font-size: 13px;"
        )
        self.badge_remaining = QLabel("⏳ Còn 0")
        self.badge_remaining.setStyleSheet(
            "background: #f0f9ff; color: #0369a1; border: 1.5px solid #bae6fd; border-radius: 6px; "
            "padding: 5px 12px; font-weight: 800; font-size: 13px;"
        )
        top_prompt_bar.addWidget(self.badge_total)
        top_prompt_bar.addWidget(self.badge_done)
        top_prompt_bar.addWidget(self.badge_error)
        top_prompt_bar.addWidget(self.badge_remaining)
        top_prompt_bar.addStretch()
        prompt_vbox.addLayout(top_prompt_bar)

        self.prompt = QPlainTextEdit()
        self.prompt.setPlaceholderText(
            "Nhập hoặc dán các prompt tại đây (mỗi dòng 1 prompt), hoặc bấm [📁 NHẬP FILE .TXT]...\n"
            "Ví dụ:\n"
            "Cinematic aerial view over misty pine forest at golden sunrise, gentle wind, 4K\n"
            "Calm turquoise ocean waves rolling onto sunlit rocky shore, slow camera glide"
        )
        self.prompt.setMinimumHeight(140)
        self.prompt.setStyleSheet(
            "QPlainTextEdit { background: #ffffff; border: 1.5px solid #cbd5e1; border-radius: 6px; padding: 8px; font-size: 13px; font-family: Consolas, monospace; }"
        )
        self.prompt.textChanged.connect(self._on_prompt_text_changed)
        prompt_vbox.addWidget(self.prompt)

        style_row = QHBoxLayout()
        style_row.addWidget(QLabel("🎨 Hậu tố phong cách (tùy chọn):"))
        self.style_suffix_edit = QLineEdit(getattr(self.settings, "veo_flow_style_suffix", "") or "")
        self.style_suffix_edit.setPlaceholderText("Ví dụ: cinematic lighting, smooth camera movement, no text, no watermark")
        self.style_suffix_edit.setMinimumHeight(32)
        self.style_suffix_edit.editingFinished.connect(self._save_settings)
        style_row.addWidget(self.style_suffix_edit, 1)
        prompt_vbox.addLayout(style_row)
        root.addWidget(prompt_card)

        # =========================================================================
        # 5. ACTIONS BAR
        # =========================================================================
        actions_card = QWidget()
        actions_card.setStyleSheet("background: #ffffff; border: 1.5px solid #e2e8f0; border-radius: 10px;")
        actions_vbox = QVBoxLayout(actions_card)
        actions_vbox.setContentsMargins(12, 10, 12, 10)
        primary_row = QHBoxLayout()
        primary_row.setSpacing(10)

        self.start_all = QPushButton("▶ Bắt đầu farm Veo 3")
        self.start_all.setMinimumHeight(40)
        self.start_all.setStyleSheet(
            "QPushButton { background: #2563eb; border: 1.5px solid #1d4ed8; color: #ffffff; font-weight: 700; font-size: 14px; border-radius: 7px; padding: 0 16px; } "
            "QPushButton:hover { background: #1d4ed8; } "
            "QPushButton:disabled { background: #e2e8f0; border-color: #cbd5e1; color: #94a3b8; }"
        )
        self.start_all.clicked.connect(self._start_batch)

        self.resume_all = QPushButton("⏯ Tiếp tục prompt chưa làm")
        self.resume_all.setMinimumHeight(40)
        self.resume_all.setStyleSheet(
            "QPushButton { background: #ecfdf5; border: 1.5px solid #10b981; color: #047857; font-weight: 700; border-radius: 7px; padding: 0 14px; font-size: 13px; }"
        )
        self.resume_all.clicked.connect(self._resume_batch)

        self.pause_all = QPushButton("⏸ Tạm dừng")
        self.pause_all.setMinimumHeight(40)
        self.pause_all.setEnabled(False)
        self.pause_all.clicked.connect(self._toggle_pause)

        self.stop_all = QPushButton("⏹ Dừng tất cả")
        self.stop_all.setMinimumHeight(40)
        self.stop_all.setEnabled(False)
        self.stop_all.setStyleSheet(
            "QPushButton { background: #fee2e2; border: 1.5px solid #f87171; color: #991b1b; font-weight: 700; border-radius: 7px; padding: 0 14px; font-size: 13px; }"
        )
        self.stop_all.clicked.connect(self._stop_batch)

        self.allocate = QPushButton("📊 Phân bổ")
        self.allocate.setMinimumHeight(40)
        self.allocate.clicked.connect(self._allocate_jobs)

        self.clear = QPushButton("🗑 Xóa dữ liệu UI")
        self.clear.setMinimumHeight(40)
        self.clear.clicked.connect(self._clear_ui)

        for btn in (self.start_all, self.resume_all, self.pause_all, self.stop_all, self.allocate, self.clear):
            primary_row.addWidget(btn)
        primary_row.addStretch()
        actions_vbox.addLayout(primary_row)
        root.addWidget(actions_card)

        self.global_status = QLabel("Tick các tài khoản Veo 3 muốn chạy, nhập prompt mỗi dòng 1 câu, rồi bấm Bắt đầu farm.")
        self.global_status.setWordWrap(True)
        self.global_status.setStyleSheet("color: #475569; font-size: 12px; padding: 2px 4px;")
        root.addWidget(self.global_status)

        # =========================================================================
        # 6. TIẾN ĐỘ & LOG HOẠT ĐỘNG
        # =========================================================================
        progress_card = QGroupBox("📊 Tiến Độ Xử Lý & Log Hoạt Động")
        progress_vbox = QVBoxLayout(progress_card)
        progress_vbox.setSpacing(8)

        self.overall_progress = QProgressBar()
        self.overall_progress.setRange(0, 100)
        self.overall_progress.setValue(0)
        self.overall_progress.setMinimumHeight(24)
        self.overall_progress.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overall_progress.setFormat("0 / 0 (0.0%)")
        self.overall_progress.setStyleSheet(
            "QProgressBar { background-color: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 6px; text-align: center; font-weight: 700; font-size: 11px; color: #0f172a; height: 24px; } "
            "QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3b82f6, stop:1 #10b981); border-radius: 5px; }"
        )
        progress_vbox.addWidget(self.overall_progress)

        self.stats_label = QLabel("Tổng: 0 • Đã hoàn thành: 0 • Lỗi: 0 • Còn lại: 0")
        self.stats_label.setStyleSheet("font-weight: 600; color: #475569; font-size: 12px;")
        progress_vbox.addWidget(self.stats_label)

        self.worker_status_labels: dict[int, QLabel] = {}
        workers_box = QHBoxLayout()
        workers_box.setSpacing(8)
        for w_idx in range(1, 6):
            lbl = QLabel(f"Luồng {w_idx}: Sẵn sàng")
            lbl.setStyleSheet("font-size: 11px; background: #f1f5f9; padding: 4px 8px; border-radius: 4px; color: #334155;")
            self.worker_status_labels[w_idx] = lbl
            workers_box.addWidget(lbl)
        progress_vbox.addLayout(workers_box)

        log_tb = QHBoxLayout()
        log_tb.addStretch()
        btn_copy_log = QPushButton("📋 Copy Log")
        btn_copy_log.clicked.connect(self._copy_log)
        btn_clear_log = QPushButton("🗑 Xóa Log")
        btn_clear_log.clicked.connect(lambda: self.logs_edit.clear())
        log_tb.addWidget(btn_copy_log)
        log_tb.addWidget(btn_clear_log)
        progress_vbox.addLayout(log_tb)

        self.logs_edit = QPlainTextEdit()
        self.logs_edit.setReadOnly(True)
        self.logs_edit.setMinimumHeight(150)
        self.logs_edit.setMaximumHeight(240)
        self.logs_edit.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 12px; background: #ffffff; border: 1.5px solid #cbd5e1; border-radius: 6px; color: #0f172a; padding: 6px;"
        )
        self.logs_edit.setPlaceholderText("Log chi tiết quá trình farm Veo 3 Flow sẽ hiển thị tại đây...")
        progress_vbox.addWidget(self.logs_edit)
        root.addWidget(progress_card)

    def _save_settings(self) -> None:
        self.settings.veo_flow_start_url = self.url_edit.text().strip() or VEO_FLOW_START_URL
        self.settings.veo_flow_headless = self.headless_check.isChecked()
        self.settings.veo_flow_concurrency = self.concurrency_spin.value()
        self.settings.veo_flow_pipeline_size = self.pipeline_spin.value()
        self.settings.veo_flow_model = self.model_combo.currentText().strip() or VEO_FLOW_MODELS[0]
        self.settings.veo_flow_mode = str(self.mode_combo.currentData() or "ingredients")
        self.settings.veo_flow_aspect_ratio = self.aspect_ratio_combo.currentText().strip() or "16:9"
        self.settings.veo_flow_duration = self.duration_combo.currentText().strip() or "8 giây"
        self.settings.veo_flow_outputs_per_prompt = int(self.outputs_combo.currentData() or 1)
        self.settings.veo_flow_resolution = self.resolution_combo.currentText().strip() or "1080p"
        self.settings.veo_flow_ensure_1080p_ffmpeg = self.ensure_1080p_check.isChecked()
        self.settings.veo_flow_style_suffix = self.style_suffix_edit.text().strip()
        self.settings.veo_flow_last_output_folder = self.output_folder.text().strip()
        self.settings.veo_flow_last_image_folder = self.image_folder.text().strip()
        self.settings_changed.emit()

    def _on_mode_changed(self) -> None:
        self._update_mode_ui()
        self._save_settings()

    def _update_mode_ui(self) -> None:
        is_frames = (self.mode_combo.currentData() == "frames")
        self.image_folder.setEnabled(is_frames)
        self.choose_images_btn.setEnabled(is_frames)

    def _choose_output_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục lưu video Veo 3", self.output_folder.text())
        if folder:
            self.output_folder.setText(folder)
            self._save_settings()

    def _choose_image_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục ảnh khung hình", self.image_folder.text())
        if folder:
            self.image_folder.setText(folder)
            imgs = self._scan_images()
            self.image_count_label.setText(f"{len(imgs)} ảnh")
            self._save_settings()

    def _scan_images(self) -> list[Path]:
        folder_text = self.image_folder.text().strip()
        if not folder_text:
            return []
        root = Path(folder_text)
        if not root.is_dir():
            return []
        return sorted(
            [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES],
            key=lambda p: p.name.lower(),
        )

    def _reload_accounts_table(self) -> None:
        self._refreshing = True
        try:
            accounts = self.account_store.all()
            current_id = self.viewing_account_combo.currentData()
            self.viewing_account_combo.clear()
            for acc in accounts:
                self.viewing_account_combo.addItem(acc.combo_label, acc.account_id)
            if current_id:
                idx = self.viewing_account_combo.findData(current_id)
                if idx >= 0:
                    self.viewing_account_combo.setCurrentIndex(idx)
            self._update_viewing_status()

            self.accounts_table.setRowCount(len(accounts))
            for row, acc in enumerate(accounts):
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                chk.setCheckState(Qt.Checked if acc.enabled else Qt.Unchecked)
                chk.setData(Qt.UserRole, acc.account_id)
                self.accounts_table.setItem(row, 0, chk)

                name_item = QTableWidgetItem(acc.name)
                name_item.setData(Qt.UserRole, acc.account_id)
                name_item.setTextAlignment(Qt.AlignCenter)
                self.accounts_table.setItem(row, 1, name_item)

                email_item = QTableWidgetItem(acc.email or "—")
                email_item.setData(Qt.UserRole, acc.account_id)
                self.accounts_table.setItem(row, 2, email_item)

                auth_item = QTableWidgetItem(acc.auth_mode_label)
                auth_item.setTextAlignment(Qt.AlignCenter)
                self.accounts_table.setItem(row, 3, auth_item)

                st_item = QTableWidgetItem(acc.status_display)
                self.accounts_table.setItem(row, 4, st_item)

                cnt_item = QTableWidgetItem(str(acc.tasks_completed))
                cnt_item.setTextAlignment(Qt.AlignCenter)
                self.accounts_table.setItem(row, 5, cnt_item)

                self._apply_row_styling(row, acc.status, acc.status_display)
        finally:
            self._refreshing = False
            enabled_count = len([a for a in self.account_store.all() if a.enabled])
            if enabled_count > 0:
                self.concurrency_spin.setRange(1, max(20, len(self.account_store.all())))
                self.concurrency_spin.setValue(enabled_count)

    def _apply_row_styling(self, row: int, status_type: str, status_text: str = "") -> None:
        if status_type == "running":
            bg, fg_name, fg_st = QColor("#ecfdf5"), QColor("#15803d"), QColor("#16a34a")
            default_st = "▶ Đang chạy tạo video"
        elif status_type in ("quota", "error", "expired"):
            bg, fg_name, fg_st = QColor("#fee2e2"), QColor("#b91c1c"), QColor("#dc2626")
            default_st = "⛔ Hết tín dụng / Lỗi"
        elif status_type == "done":
            bg, fg_name, fg_st = QColor("#f0fdf4"), QColor("#15803d"), QColor("#16a34a")
            default_st = "✔ Đã hoàn tất"
        elif status_type == "active":
            bg, fg_name, fg_st = QColor("#ffffff"), QColor("#15803d"), QColor("#16a34a")
            default_st = "🟢 Đang hoạt động"
        elif status_type == "need_login":
            bg, fg_name, fg_st = QColor("#ffffff"), QColor("#334155"), QColor("#b45309")
            default_st = "🟡 Chưa đăng nhập"
        else:
            bg, fg_name, fg_st = QColor("#ffffff"), QColor("#334155"), QColor("#64748b")
            default_st = "⚪ Sẵn sàng"

        text = status_text or default_st
        for col in range(self.accounts_table.columnCount()):
            item = self.accounts_table.item(row, col)
            if item:
                item.setBackground(bg)
                if col == 1:
                    item.setForeground(fg_name)
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                elif col == 4:
                    item.setText(text)
                    item.setForeground(fg_st)
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)

    def _update_account_realtime_row(self, account_id: str, status_type: str, status_text: str) -> None:
        try:
            self.account_store.update_status(account_id, status_type, status_text, last_checked=time.strftime("%d/%m %H:%M"))
        except Exception:
            pass
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            if item and item.data(Qt.UserRole) == account_id:
                self._apply_row_styling(row, status_type, status_text)
                break
        self._update_viewing_status()

    def _on_header_section_clicked(self, logical_index: int) -> None:
        if logical_index == 2:
            emails = [a.email for a in self.account_store.all() if a.email]
            if emails:
                QApplication.clipboard().setText("\n".join(emails))
                self.global_status.setText(f"📋 Đã copy {len(emails)} email vào Clipboard!")

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._refreshing or item.column() != 0:
            return
        acc_id = item.data(Qt.UserRole)
        if acc_id:
            self.account_store.set_enabled(acc_id, item.checkState() == Qt.Checked)
            enabled_count = len(self._get_enabled_accounts())
            if enabled_count > 0:
                self.concurrency_spin.setValue(enabled_count)

    def _on_table_row_clicked(self, item: QTableWidgetItem) -> None:
        row_id_item = self.accounts_table.item(item.row(), 0)
        if row_id_item:
            acc_id = row_id_item.data(Qt.UserRole)
            idx = self.viewing_account_combo.findData(acc_id)
            if idx >= 0:
                self.viewing_account_combo.setCurrentIndex(idx)

    def _on_viewing_account_changed(self) -> None:
        self._update_viewing_status()

    def _update_viewing_status(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        self.viewing_status_label.setText(acc.status_display if acc else "⚪ Chưa chọn tài khoản")

    def _set_all_enabled(self, enabled: bool) -> None:
        for acc in self.account_store.all():
            self.account_store.set_enabled(acc.account_id, enabled)
        self._reload_accounts_table()

    def _open_add_account_dialog(self) -> None:
        dlg = AddVeoFlowAccountDialog(self.account_store.next_name(), self)
        if dlg.exec() == QDialog.Accepted:
            name, email = dlg.get_data()
            acc = self.account_store.create_account(name, email)
            self._reload_accounts_table()
            idx = self.viewing_account_combo.findData(acc.account_id)
            if idx >= 0:
                self.viewing_account_combo.setCurrentIndex(idx)
            res = QMessageBox.question(
                self,
                "Đăng nhập Google Flow",
                f"Đã tạo tài khoản '{acc.name}'. Mở Chrome để đăng nhập Google vào Veo Flow ngay?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if res == QMessageBox.Yes:
                self._open_browser_for_account(acc)

    def _open_browser_for_current_account(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        if not acc:
            QMessageBox.warning(self, "Chú ý", "Hãy tạo hoặc chọn một tài khoản Veo 3 trước.")
            return
        self._open_browser_for_account(acc)

    def _open_browser_for_account(self, account: VeoFlowAccount) -> None:
        existing = self._login_threads.get(account.account_id)
        if existing and existing.isRunning():
            QMessageBox.information(
                self,
                "Chrome đang mở",
                f"Cửa sổ Chrome đăng nhập cho '{account.name}' đang mở. Hãy đăng nhập xong rồi đóng cửa sổ Chrome đó.",
            )
            return

        start_url = self.url_edit.text().strip() or VEO_FLOW_START_URL
        t = VeoFlowManualLoginThread(account, start_url=start_url, parent=self)
        t.login_finished.connect(self._on_manual_login_finished)
        self._login_threads[account.account_id] = t
        t.start()
        self._on_batch_log(f"🌐 Đang mở Chrome cho tài khoản [{account.name}] để đăng nhập Google Flow...")
        QMessageBox.information(
            self,
            "Đăng nhập Google Flow",
            f"Trình duyệt Chrome đã mở với profile riêng của '{account.name}'.\n\n"
            "1. Đăng nhập tài khoản Google và mở trang Google Flow bình thường.\n"
            "2. ĐÓNG cửa sổ Chrome này trước khi bấm Bắt đầu farm (Chrome chỉ cho phép 1 cửa sổ giữ khóa thư mục Profile cùng lúc — đóng lại để luồng farm dùng lại đúng phiên vừa đăng nhập).",
        )

    def _on_manual_login_finished(self, account_id: str, has_session: bool, message: str) -> None:
        self._login_threads.pop(account_id, None)
        acc = self.account_store.get(account_id)
        acc_label = acc.name if acc else account_id
        if has_session:
            self.account_store.mark_profile_logged_in(account_id, "Đã lưu phiên Chrome Profile")
        else:
            self.account_store.update_status(account_id, "need_login", message)
        self._reload_accounts_table()
        self._on_batch_log(f"ℹ [{acc_label}]: {message}")

    def _running_login_account_names(self, accounts: list[VeoFlowAccount]) -> list[str]:
        names: list[str] = []
        for acc in accounts:
            thread = self._login_threads.get(acc.account_id)
            if thread is not None and thread.isRunning():
                names.append(acc.name or acc.account_id)
        return names

    def _import_cookie_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Chọn file Cookie (.txt, .json)", "", "Cookie files (*.txt *.json);;All files (*.*)")
        if not files:
            return
        added = self.account_store.import_from_files(files)
        self._reload_accounts_table()
        QMessageBox.information(self, "Nhập File Cookie", f"Đã thêm {len(added)} tài khoản Veo 3 từ file cookie.")

    def _import_cookie_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục chứa file Cookie (.json, .txt)")
        if not folder:
            return
        try:
            added = self.account_store.import_from_folder(folder)
            self._reload_accounts_table()
            QMessageBox.information(self, "Nhập Thư Mục Cookie", f"Đã thêm {len(added)} tài khoản Veo 3.")
        except Exception as exc:
            QMessageBox.critical(self, "Lỗi", str(exc))

    def _open_paste_cookie_dialog(self) -> None:
        dlg = VeoFlowPasteCookieDialog(self.account_store.next_name(), self)
        if dlg.exec() == QDialog.Accepted:
            raw, name, email = dlg.get_data()
            if not raw:
                QMessageBox.warning(self, "Thiếu dữ liệu", "Vui lòng dán cookie vào khung.")
                return
            try:
                acc = self.account_store.import_from_json(raw, default_name=name, default_email=email)
                self._reload_accounts_table()
                idx = self.viewing_account_combo.findData(acc.account_id)
                if idx >= 0:
                    self.viewing_account_combo.setCurrentIndex(idx)
                QMessageBox.information(self, "Thành công", f"Đã thêm tài khoản {acc.combo_label} ({len(acc.cookies)} cookies).")
            except Exception as exc:
                QMessageBox.critical(self, "Lỗi Cookie", str(exc))

    def _open_edit_email_dialog(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        if not acc:
            return
        dlg = VeoFlowEditEmailDialog(acc.name, acc.email, self)
        if dlg.exec() == QDialog.Accepted:
            self.account_store.update_email(acc.account_id, dlg.get_email())
            self._reload_accounts_table()

    def _open_compare_cookie_dialog(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        if acc:
            VeoFlowInspectCookieDialog(acc, self).exec()

    def _delete_current_account(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        if not acc:
            return
        if QMessageBox.question(self, "Xác nhận xóa", f"Xóa tài khoản '{acc.name}'?", QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes:
            self.account_store.delete(acc.account_id)
            self._reload_accounts_table()

    def _delete_all_accounts(self) -> None:
        if QMessageBox.question(self, "Xác nhận xóa tất cả", "Xóa toàn bộ tài khoản Veo 3?", QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes:
            self.account_store.clear_all()
            self._reload_accounts_table()

    def _check_current_account(self) -> None:
        acc_id = self.viewing_account_combo.currentData()
        acc = self.account_store.get(acc_id) if acc_id else None
        if not acc:
            return
        open_logins = self._running_login_account_names([acc])
        if open_logins:
            QMessageBox.warning(
                self,
                "Chrome đăng nhập đang mở",
                f"Tài khoản {', '.join(open_logins)} đang mở cửa sổ Chrome đăng nhập.\n\n"
                "Hãy đăng nhập xong và ĐÓNG cửa sổ Chrome đó trước để lưu session xuống ổ đĩa rồi bấm Kiểm tra.",
            )
            return
        self.btn_check_account.setEnabled(False)
        self.btn_check_all.setEnabled(False)
        self.viewing_status_label.setText("🔄 Đang kiểm tra…")
        self._active_checker = VeoFlowAccountCheckerThread(
            [acc],
            headless=self.headless_check.isChecked(),
            start_url=self.url_edit.text().strip() or VEO_FLOW_START_URL,
            parent=self,
        )
        self._active_checker.account_checked.connect(self._on_account_checked)
        self._active_checker.all_finished.connect(lambda _a, _t: self._on_checking_finished())
        self._active_checker.start()

    def _check_all_accounts(self) -> None:
        accounts = self.account_store.all()
        if not accounts:
            QMessageBox.information(self, "Chưa có tài khoản", "Hãy thêm tài khoản Veo 3 trước.")
            return
        open_logins = self._running_login_account_names(accounts)
        if open_logins:
            QMessageBox.warning(
                self,
                "Chrome đăng nhập đang mở",
                f"Tài khoản {', '.join(open_logins)} đang mở cửa sổ Chrome đăng nhập.\n\n"
                "Hãy đóng cửa sổ Chrome đăng nhập trước để lưu cookie rồi bấm Kiểm tra tất cả.",
            )
            return
        self.btn_check_account.setEnabled(False)
        self.btn_check_all.setEnabled(False)
        self._active_checker = VeoFlowAccountCheckerThread(
            accounts,
            headless=self.headless_check.isChecked(),
            start_url=self.url_edit.text().strip() or VEO_FLOW_START_URL,
            parent=self,
        )
        self._active_checker.account_checked.connect(self._on_account_checked)
        self._active_checker.all_finished.connect(lambda a, t: (self._on_checking_finished(), QMessageBox.information(self, "Kết quả kiểm tra", f"🟢 Đang hoạt động: {a}/{t} tài khoản.")))
        self._active_checker.start()

    def _on_account_checked(self, account_id: str, is_active: bool, message: str, time_str: str, detected_email: str) -> None:
        status_key = "active" if is_active else ("need_login" if "đăng nhập" in message.lower() else "expired")
        self.account_store.update_status(account_id, status_key, message, last_checked=time_str)
        if detected_email:
            self.account_store.update_email(account_id, detected_email)
        self._reload_accounts_table()

    def _on_checking_finished(self) -> None:
        self.btn_check_account.setEnabled(True)
        self.btn_check_all.setEnabled(True)

    def _import_prompts_file(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(self, "Chọn file prompt (.txt)", "", "Text files (*.txt);;All files (*.*)")
        if not file_path:
            return
        content = ""
        for encoding in ("utf-8-sig", "utf-8", "utf-16", "cp1258", "latin-1"):
            try:
                content = Path(file_path).read_text(encoding=encoding)
                break
            except UnicodeDecodeError:
                continue
        if not content.strip():
            QMessageBox.warning(self, "File rỗng", "File .txt không có nội dung.")
            return
        self.prompt.setPlainText(content)
        lines = parse_prompt_lines(content)
        self.global_status.setText(f"Đã nạp {len(lines):,} prompt từ {Path(file_path).name}")

    def _on_prompt_text_changed(self) -> None:
        if self._active_runner and self._active_runner.isRunning():
            return
        total = len(parse_prompt_lines(self.prompt.toPlainText()))
        self._update_prompt_badges(total, 0, 0, total)
        self.overall_progress.setRange(0, max(1, total))
        self.overall_progress.setValue(0)
        self.overall_progress.setFormat(f"0 / {total:,} video (0.0%)" if total > 0 else "0 / 0 (0.0%)")

    def _update_prompt_badges(self, total: int, done: int, error: int, remaining: int) -> None:
        self.badge_total.setText(f"📋 Tổng {total:,}")
        self.badge_done.setText(f"✔ Done {done:,}")
        self.badge_error.setText(f"✖ Lỗi {error:,}")
        self.badge_remaining.setText(f"⏳ Còn {remaining:,}")

    def _get_enabled_accounts(self) -> list[VeoFlowAccount]:
        return [acc for acc in self.account_store.all() if acc.enabled]

    def _collect_flow_settings(self) -> VeoFlowSettings:
        return VeoFlowSettings(
            start_url=self.url_edit.text().strip() or VEO_FLOW_START_URL,
            model=self.model_combo.currentText().strip() or VEO_FLOW_MODELS[0],
            mode=str(self.mode_combo.currentData() or "ingredients"),
            aspect_ratio=self.aspect_ratio_combo.currentText().strip() or "16:9",
            duration=self.duration_combo.currentText().strip() or "8 giây",
            outputs_per_prompt=int(self.outputs_combo.currentData() or 1),
            target_resolution=self.resolution_combo.currentText().strip() or "1080p",
            ensure_1080p_ffmpeg=self.ensure_1080p_check.isChecked(),
            style_suffix=self.style_suffix_edit.text().strip(),
            pipeline_size=self.pipeline_spin.value(),
            ffmpeg_path=getattr(self.settings, "ffmpeg_path", "ffmpeg") or "ffmpeg",
            ffprobe_path=getattr(self.settings, "ffprobe_path", "ffprobe") or "ffprobe",
        )

    def _allocate_jobs(self) -> None:
        active_accounts = self._get_enabled_accounts()
        if not active_accounts:
            QMessageBox.warning(self, "Chưa chọn tài khoản", "Hãy tick ít nhất 1 tài khoản Veo 3 trong bảng.")
            return
        lines = parse_prompt_lines(self.prompt.toPlainText())
        if not lines:
            QMessageBox.warning(self, "Thiếu Prompt", "Hãy nhập danh sách prompt hoặc nạp file .txt.")
            return
        out_cnt = int(self.outputs_combo.currentData() or 1)
        self.global_status.setText(
            f"Đã phân bổ {len(lines):,} prompt (x{out_cnt} = {len(lines) * out_cnt:,} video) "
            f"qua {len(active_accounts)} tài khoản ({self.model_combo.currentText().strip()})."
        )

    def _start_batch(self) -> None:
        self._launch_batch(is_resume=False)

    def _resume_batch(self) -> None:
        self._launch_batch(is_resume=True)

    def _launch_batch(self, *, is_resume: bool) -> None:
        if self._active_runner and self._active_runner.isRunning():
            QMessageBox.information(self, "Đang chạy", "Tiến trình farm Veo 3 đang chạy.")
            return

        active_accounts = self._get_enabled_accounts()
        if not active_accounts:
            QMessageBox.warning(self, "Chưa chọn tài khoản", "Hãy tick ít nhất 1 tài khoản Veo 3 để chạy.")
            return
        open_logins = self._running_login_account_names(active_accounts)
        if open_logins:
            QMessageBox.warning(
                self,
                "Chrome đăng nhập đang mở",
                f"Tài khoản {', '.join(open_logins)} vẫn đang mở cửa sổ Chrome đăng nhập.\n\n"
                "Hãy đóng cửa sổ Chrome đăng nhập trước để Chrome lưu cookie hoàn chỉnh, tránh xung đột khóa Profile rồi bấm Bắt đầu farm.",
            )
            return

        lines = parse_prompt_lines(self.prompt.toPlainText())
        if not lines:
            QMessageBox.warning(self, "Thiếu Prompt", "Danh sách prompt không được để trống.")
            return

        out_text = self.output_folder.text().strip()
        if not out_text:
            QMessageBox.warning(self, "Thiếu thư mục lưu", "Vui lòng chọn thư mục xuất video.")
            return
        output_dir = Path(out_text)
        output_dir.mkdir(parents=True, exist_ok=True)

        flow_settings = self._collect_flow_settings()
        images = self._scan_images() if flow_settings.mode == "frames" else []

        done_ids: set[int] = set()
        if is_resume:
            done_ids = scan_completed_prompt_ids(output_dir, flow_settings.outputs_per_prompt)

        prompt_items: list[tuple[int, str, Path | None]] = []
        for pid, text in enumerate(lines, start=1):
            if pid in done_ids:
                continue
            img = images[pid - 1] if (images and pid - 1 < len(images)) else None
            prompt_items.append((pid, text, img))

        if not prompt_items:
            QMessageBox.information(self, "Đã hoàn thành tất cả", f"Tất cả {len(lines)} prompt đều đã có video trong:\n{output_dir}")
            return

        self._save_settings()
        concurrency = min(max(1, self.concurrency_spin.value()), len(active_accounts))

        self.start_all.setEnabled(False)
        self.resume_all.setEnabled(False)
        self.pause_all.setEnabled(True)
        self.pause_all.setText("⏸ Tạm dừng")
        self.stop_all.setEnabled(True)
        if not is_resume:
            self.logs_edit.clear()

        initial_done = len(done_ids) if is_resume else 0
        self._on_batch_stats(len(lines), initial_done, 0, len(lines) - initial_done)

        self._active_runner = VeoFlowBatchRunnerThread(
            accounts=active_accounts,
            prompt_items=prompt_items,
            output_dir=output_dir,
            settings=flow_settings,
            concurrency=concurrency,
            headless=self.headless_check.isChecked(),
            total_prompts=len(lines),
            initial_completed=initial_done,
            parent=self,
        )
        self._active_runner.progress_signal.connect(self._on_batch_progress)
        self._active_runner.stats_signal.connect(self._on_batch_stats)
        self._active_runner.log_signal.connect(self._on_batch_log)
        self._active_runner.worker_status_signal.connect(self._on_worker_status)
        self._active_runner.account_completed_signal.connect(self._on_account_task_completed)
        self._active_runner.account_email_found_signal.connect(self._on_account_email_found)
        self._active_runner.account_status_signal.connect(self._update_account_realtime_row)
        self._active_runner.batch_finished_signal.connect(self._on_batch_finished)
        self._active_runner.start()

    def _toggle_pause(self) -> None:
        if self._active_runner and self._active_runner.isRunning():
            paused = self._active_runner.toggle_pause()
            self.pause_all.setText("▶ Tiếp tục" if paused else "⏸ Tạm dừng")

    def _stop_batch(self) -> None:
        if self._active_runner and self._active_runner.isRunning():
            self._active_runner.stop()
            self.global_status.setText("Đang dừng các luồng Veo 3 Flow...")
            self.stop_all.setEnabled(False)
            self.pause_all.setEnabled(False)

    def _on_batch_progress(self, percent: int, text: str) -> None:
        self.global_status.setText(text)
        if percent >= 100:
            max_v = self.overall_progress.maximum()
            self.overall_progress.setValue(max_v)

    def _on_batch_stats(self, total: int, completed: int, failed: int, remaining: int) -> None:
        self._update_prompt_badges(total, completed, failed, remaining)
        self.stats_label.setText(
            f"Tổng: {total:,} • Đã hoàn thành: {completed:,} • Lỗi: {failed:,} • Còn lại: {remaining:,}"
        )
        done_count = completed + failed
        max_total = max(1, total)
        self.overall_progress.setRange(0, max_total)
        self.overall_progress.setValue(min(done_count, max_total))
        pct = (done_count / max_total) * 100
        self.overall_progress.setFormat(f"{done_count:,} / {total:,} video ({pct:.1f}%)")

    def _on_batch_log(self, message: str) -> None:
        now_ts = time.strftime("%H:%M:%S")
        self.logs_edit.appendPlainText(f"[{now_ts}] {message}")
        sb = self.logs_edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.logs_edit.toPlainText())
        self.global_status.setText("📋 Đã copy toàn bộ log Veo 3 Flow!")

    def _on_worker_status(self, worker_idx: int, status_text: str) -> None:
        if worker_idx in self.worker_status_labels:
            self.worker_status_labels[worker_idx].setText(f"Luồng {worker_idx}: {status_text}")

    def _on_account_task_completed(self, account_id: str, count: int) -> None:
        acc = self.account_store.get(account_id)
        if acc:
            acc.tasks_completed += int(count)
            self.account_store.save(acc)
            self._reload_accounts_table()

    def _on_account_email_found(self, account_id: str, detected_email: str) -> None:
        if detected_email:
            self.account_store.update_email(account_id, detected_email)
            self._reload_accounts_table()

    def _on_batch_finished(self, success: bool, summary: str) -> None:
        self.start_all.setEnabled(True)
        self.resume_all.setEnabled(True)
        self.pause_all.setEnabled(False)
        self.pause_all.setText("⏸ Tạm dừng")
        self.stop_all.setEnabled(False)
        for w_idx in self.worker_status_labels:
            self.worker_status_labels[w_idx].setText(f"Luồng {w_idx}: Sẵn sàng")
        if success:
            QMessageBox.information(self, "Hoàn tất Farm Veo 3", summary)
        else:
            QMessageBox.warning(self, "Farm Veo 3 Kết Thúc", summary)

    def _clear_ui(self) -> None:
        if self._active_runner and self._active_runner.isRunning():
            self._active_runner.stop()
            self._active_runner.wait(2000)
            self._active_runner = None
        self.start_all.setEnabled(True)
        self.resume_all.setEnabled(True)
        self.pause_all.setEnabled(False)
        self.stop_all.setEnabled(False)
        for w_idx in self.worker_status_labels:
            self.worker_status_labels[w_idx].setText(f"Luồng {w_idx}: Sẵn sàng")
        self.prompt.clear()
        self.logs_edit.clear()
        self.overall_progress.setRange(0, 100)
        self.overall_progress.setValue(0)
        self.overall_progress.setFormat("0 / 0 (0.0%)")
        self._update_prompt_badges(0, 0, 0, 0)
        self.stats_label.setText("Tổng: 0 • Đã hoàn thành: 0 • Lỗi: 0 • Còn lại: 0")
        self.global_status.setText("Đã xóa sạch dữ liệu UI và dừng tiến trình cũ.")
