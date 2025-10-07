import sys
import os
import re
import json
import shutil
import subprocess
import shlex
import datetime
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QMessageBox
from typing import List
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QSettings
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import (
    QApplication, QWidget, QLabel, QLineEdit, QPushButton, QVBoxLayout, QHBoxLayout,
    QComboBox, QCheckBox, QFileDialog, QProgressBar, QMessageBox, QTextEdit, QGroupBox,
    QFormLayout, QSizePolicy, QSpacerItem, QRadioButton, QButtonGroup
)

if sys.platform == "win32":
    CREATE_NO_WINDOW = 0x08000000
else:
    CREATE_NO_WINDOW = 0

# -------------------------
# Utilities
# -------------------------

TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")

def parse_hhmmss(s: str) -> int:
    if not TIME_RE.match(s):
        raise ValueError("Time must be HH:MM:SS (e.g., 00:01:30)")
    h, m, sec = map(int, s.split(":"))
    return h * 3600 + m * 60 + sec

def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:\*?"<>|]+', "_", name).strip()

def ensure_tools_or_exit(parent=None):
    missing = []
    if not shutil.which("yt-dlp"):
        missing.append("yt-dlp")
    if not shutil.which("ffmpeg"):
        missing.append("ffmpeg")
    if missing:
        msg = "Missing required tools: " + ", ".join(missing) + "\nPlease install them and ensure they are in PATH."
        if parent:
            QMessageBox.critical(parent, "Missing Tools", msg)
        else:
            print(msg)
        sys.exit(1)

def human_bitrate(fmt: dict) -> str:
    for key in ("tbr", "vbr", "abr"):
        v = fmt.get(key)
        if v:
            try:
                v = float(v)
                if v >= 1000:
                    return f"{v / 1000:.1f} Mbps"
                return f"{int(v)} kbps"
            except Exception:
                pass
    return ""

def human_filesize(fmt: dict) -> str:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if not size:
        return ""
    try:
        size = float(size)
        if size >= 1024 ** 3:
            return f"{size / 1024 ** 3:.2f} GB"
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.0f} KB"
        return f"{int(size)} B"
    except Exception:
        return ""

def build_format_label(f: dict) -> str:
    itag = str(f.get("format_id", ""))
    ext = str(f.get("ext", "")).upper()
    vcodec = str(f.get("vcodec", "none"))
    acodec = str(f.get("acodec", "none"))
    fps = f.get("fps")
    fps_txt = f"{int(fps)}fps" if isinstance(fps, (int, float)) and fps else ""
    height = f.get("height")
    res_txt = f"{int(height)}p" if isinstance(height, (int, float)) and height else ""
    note = str(f.get("format_note", "") or f.get("quality", ""))
    br = human_bitrate(f)
    size = human_filesize(f)
    if vcodec != "none" and acodec != "none":
        typ = "AV"
    elif vcodec != "none":
        typ = "V"
    elif acodec != "none":
        typ = "A"
    else:
        typ = "-"
    parts = [f"{itag}", ext or "—", typ]
    meta = " · ".join(x for x in [res_txt, fps_txt, note, br, size] if x)
    if meta:
        parts.append(meta)
    parts.append(f"v:{vcodec if vcodec != 'none' else '-'} / a:{acodec if acodec != 'none' else '-'}")
    return " | ".join(parts)

# -------------------------
# Threads
# -------------------------
class FormatFetcher(QThread):
    progress = pyqtSignal(str)
    done = pyqtSignal(dict, list)      # (info_json, formats_list)
    error = pyqtSignal(str)

    def __init__(self, url: str):
        super().__init__()
        self.url = url

    def run(self):
        try:
            self.progress.emit("Fetching formats…")
            cmd = ["yt-dlp", "--no-warnings", "--dump-single-json", "-R", "2", "--fragment-retries", "2", self.url]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW
            )
            out_lines: List[str] = []
            for line in proc.stdout:
                out_lines.append(line)
            proc.wait()
            if proc.returncode != 0:
                self.error.emit("Failed to fetch formats:\n" + "".join(out_lines))
                return
            stdout = "".join(out_lines)
            try:
                info = json.loads(stdout)
            except json.JSONDecodeError:
                # Try to extract the last JSON object if logs mixed in
                m = re.search(r'(\{.*\})\s*$', stdout, re.DOTALL)
                if not m:
                    self.error.emit("Could not parse format list from yt-dlp output.")
                    return
                info = json.loads(m.group(1))
            formats = info.get("formats", []) or []
            prepared = []
            for f in formats:
                prepared.append({
                    "raw": f,
                    "format_id": str(f.get("format_id", "")),
                    "vcodec": str(f.get("vcodec", "none")),
                    "acodec": str(f.get("acodec", "none")),
                    "ext": str(f.get("ext", "")),
                    "label": build_format_label(f)
                })
            title = info.get("title", "video")
            self.progress.emit(f"Found {len(prepared)} formats for: {title}")
            self.done.emit(info, prepared)
        except Exception as e:
            self.error.emit(f"Error while fetching formats: {e}")

class Downloader(QThread):
    log = pyqtSignal(str)
    percent = pyqtSignal(int)
    done = pyqtSignal(bool, str)

    def __init__(self, url: str, clip_start: str, clip_end: str, format_id: str, out_dir: str, container: str, title: str, full_video: bool):
        super().__init__()
        self.url = url
        self.clip_start = clip_start
        self.clip_end = clip_end
        self.format_id = format_id
        self.out_dir = out_dir
        self.container = container.lower()
        self.title = title
        self.full_video = full_video

    def run(self):
        try:
            os.makedirs(self.out_dir, exist_ok=True)
            safe_title = sanitize_filename(self.title or "video")
            safe_start = self.clip_start.replace(":", "#")
            safe_end = self.clip_end.replace(":", "#")
            out_base = f"{safe_title}_{safe_start}_{safe_end}_clip" if not self.full_video else f"{safe_title}_full"
            out_templ = os.path.join(self.out_dir, out_base + ".%(ext)s")
            section = f"*{self.clip_start}-{self.clip_end}"
            fmt = self.format_id
            if fmt == "AUTO":
                fmt = "best[ext=mp4][protocol!*=dash]/18/bestvideo+bestaudio/best"
            cmd = [
                "yt-dlp",
                "-f", str(fmt),
                "-o", str(out_templ),
                "-R", "3", "--fragment-retries", "3",
                "--no-warnings"
            ]
            if not self.full_video:
                cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]
            cmd += ["--merge-output-format", self.container, self.url]
            try:
                self.log.emit("Starting…")
                self.log.emit("Command: " + shlex.join([str(x) for x in cmd]))
            except Exception:
                self.log.emit("Command: " + " ".join([str(x) for x in cmd]))
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW
            )

            
            last_percent = 0
            for line in proc.stdout:
                line = line.rstrip()
                self.log.emit(line)
                m = re.search(r"\[download\]\s+([\d\.]+)%", line)
                if m:
                    try:
                        p = int(float(m.group(1)))
                        if p != last_percent:
                            last_percent = p
                            self.percent.emit(p)
                    except Exception:
                        pass
            proc.wait()
            success = (proc.returncode == 0)
            final_path = self._find_final_file(self.out_dir, out_base, self.container)
            if success and final_path:
                self.log.emit(f"✅ Done: {final_path}")
                self.percent.emit(100)
                self.done.emit(True, final_path)
            else:
                self.log.emit("❌ Download failed (check log above).")
                self.done.emit(False, "")
        except Exception as e:
            self.log.emit(f"❌ Error: {e}")
            self.done.emit(False, "")

    def _find_final_file(self, directory: str, base_prefix: str, container: str) -> str:
        try:
            candidates = [os.path.join(directory, fn) for fn in os.listdir(directory) if fn.startswith(base_prefix)]
        except Exception:
            return ""
        for p in candidates:
            if p.lower().endswith("." + container):
                return p
        if candidates:
            candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            return candidates[0]
        return ""

# -------------------------
# Main Window
# -------------------------
class ClipDownloader(QWidget):
    def __init__(self):
        super().__init__()
        expiration_date = datetime.date(2025, 12, 1)  # year, month, day

        if datetime.date.today() > expiration_date:
            QMessageBox.critical(
                self, "Expired",
                f"This application expired on {expiration_date}. Please update to the latest version."
            )
            # Exit the app immediately
            sys.exit(0)
        ensure_tools_or_exit(self)
        self.settings = QSettings("AsgharMadni", "ClipDownloaderPro")
        self.info_json = {}
        self.formats_all = []   # prepared dicts
        self.setWindowTitle("Youtube Downloader Pro — Developed by Asghar Madni")
        self.resize(980, 680)
        self.build_ui()
        self.setWindowIcon(QIcon("ydp_icon.ico"))
        self.apply_dark_theme()
        self.restore_state()

    def build_ui(self):
        root = QVBoxLayout(self)
        # Source group
        src_box = QGroupBox("Source")
        src_layout = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("Paste video URL (YouTube or any yt-dlp supported site)…")
        self.fetch_btn = QPushButton("Fetch Formats")
        self.fetch_btn.clicked.connect(self.fetch_formats)
        src_layout.addWidget(QLabel("URL:"))
        src_layout.addWidget(self.url_edit, stretch=1)
        src_layout.addWidget(self.fetch_btn)
        src_box.setLayout(src_layout)
        # Options group
        opt_box = QGroupBox("Options")
        opt_layout = QHBoxLayout()
        # Mutually exclusive filters
        self.chk_video_only = QCheckBox("Video Only")
        self.chk_audio_only = QCheckBox("Audio Only")
        self.chk_video_only.stateChanged.connect(self._enforce_filter_exclusive)
        self.chk_audio_only.stateChanged.connect(self._enforce_filter_exclusive)
        # Full vs Clip radio
        self.radio_group = QButtonGroup(self)
        self.radio_clip = QRadioButton("Clip")
        self.radio_full = QRadioButton("Full video")
        self.radio_clip.setChecked(True)
        self.radio_group.addButton(self.radio_clip)
        self.radio_group.addButton(self.radio_full)
        self.radio_clip.toggled.connect(self._toggle_clip_inputs)
        self.container_combo = QComboBox()
        self.container_combo.addItems(["mp4", "mkv", "webm"])
        self.out_dir_edit = QLineEdit()
        self.out_dir_edit.setPlaceholderText("Output folder…")
        out_btn = QPushButton("Browse")
        out_btn.clicked.connect(self.pick_output_dir)
        opt_layout.addWidget(self.chk_video_only)
        opt_layout.addWidget(self.chk_audio_only)
        opt_layout.addSpacing(12)
        opt_layout.addWidget(QLabel("Mode:"))
        opt_layout.addWidget(self.radio_clip)
        opt_layout.addWidget(self.radio_full)
        opt_layout.addSpacing(12)
        opt_layout.addWidget(QLabel("Container:"))
        opt_layout.addWidget(self.container_combo)
        opt_layout.addSpacing(12)
        opt_layout.addWidget(QLabel("Folder:"))
        opt_layout.addWidget(self.out_dir_edit, stretch=1)
        opt_layout.addWidget(out_btn)
        opt_box.setLayout(opt_layout)
        # Clip & Format group
        clip_box = QGroupBox("Clip & Format")
        form = QFormLayout()
        self.start_edit = QLineEdit("00:00:00")
        self.end_edit = QLineEdit("00:00:20")
        top_line = QHBoxLayout()
        self.format_combo = QComboBox()
        self.format_combo.setMinimumWidth(700)
        self.format_combo.setDisabled(True)
        self.refresh_btn = QPushButton("Refresh Formats")
        self.refresh_btn.clicked.connect(self.fetch_formats)
        top_line.addWidget(self.format_combo, stretch=1)
        top_line.addWidget(self.refresh_btn)
        form.addRow(QLabel("Start (HH:MM:SS):"), self.start_edit)
        form.addRow(QLabel("End (HH:MM:SS):"), self.end_edit)
        form.addRow(QLabel("Select Format:"), QWidget())
        form.addRow(top_line)
        clip_box.setLayout(form)
        # Actions
        act_line = QHBoxLayout()
        act_line.addSpacerItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        self.download_btn = QPushButton("Download")
        self.download_btn.clicked.connect(self.download_clip)
        act_line.addWidget(self.download_btn)
        # Progress + Log
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Logs will appear here…")
        root.addWidget(src_box)
        root.addWidget(opt_box)
        root.addWidget(clip_box)
        root.addLayout(act_line)
        root.addWidget(self.progress)
        root.addWidget(self.log, stretch=1)
        self.chk_video_only.stateChanged.connect(self.populate_formats)
        self.chk_audio_only.stateChanged.connect(self.populate_formats)
        self._toggle_clip_inputs()

    # Theme and State methods
    def apply_dark_theme(self):
        QApplication.setStyle("Fusion")
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Window, QColor(18, 18, 18))
        palette.setColor(QPalette.ColorRole.Base, QColor(24, 24, 24))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor(30, 30, 30))
        palette.setColor(QPalette.ColorRole.ToolTipBase, Qt.GlobalColor.white)
        palette.setColor(QPalette.ColorRole.ToolTipText, Qt.GlobalColor.white)
        palette.setColor(QPalette.ColorRole.Text, Qt.GlobalColor.white)
        palette.setColor(QPalette.ColorRole.Button, QColor(38, 38, 38))
        palette.setColor(QPalette.ColorRole.ButtonText, Qt.GlobalColor.white)
        palette.setColor(QPalette.ColorRole.WindowText, Qt.GlobalColor.white)
        palette.setColor(QPalette.ColorRole.Highlight, QColor(64, 128, 255))
        palette.setColor(QPalette.ColorRole.HighlightedText, Qt.GlobalColor.black)
        self.setPalette(palette)
        self.setStyleSheet("""
            QGroupBox { border: 1px solid #444; border-radius: 6px; margin-top: 8px; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #cfcfcf; }
            QLabel { color: #e0e0e0; }
            QLineEdit, QComboBox, QTextEdit { border: 1px solid #555; border-radius: 4px; padding: 6px; background: #161616; color: #eaeaea; }
            QPushButton { background: #2b2b2b; border: 1px solid #555; padding: 8px 12px; border-radius: 6px; color: #eaeaea; }
            QPushButton:hover { background: #3a3a3a; }
            QProgressBar { border: 1px solid #555; border-radius: 4px; text-align: center; color: white; }
            QProgressBar::chunk { background-color: #4090ff; }
        """)

    def restore_state(self):
        self.url_edit.setText(self.settings.value("url", ""))
        self.out_dir_edit.setText(self.settings.value("outdir", os.path.expanduser("~/Downloads")))
        self.start_edit.setText(self.settings.value("start", "00:00:00"))
        self.end_edit.setText(self.settings.value("end", "00:00:20"))
        self.container_combo.setCurrentText(self.settings.value("container", "mp4"))
        vonly = self.settings.value("vonly", "false")
        aonly = self.settings.value("aonly", "false")
        self.chk_video_only.setChecked(vonly == "true" or vonly is True)
        self.chk_audio_only.setChecked(aonly == "true" or aonly is True)

    def save_state(self):
        self.settings.setValue("url", self.url_edit.text().strip())
        self.settings.setValue("outdir", self.out_dir_edit.text().strip())
        self.settings.setValue("start", self.start_edit.text().strip())
        self.settings.setValue("end", self.end_edit.text().strip())
        self.settings.setValue("container", self.container_combo.currentText())
        self.settings.setValue("vonly", "true" if self.chk_video_only.isChecked() else "false")
        self.settings.setValue("aonly", "true" if self.chk_audio_only.isChecked() else "false")

    # Helpers
    def append_log(self, s: str):
        try:
            self.log.append(s)
            self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
        except Exception:
            pass

    def _enforce_filter_exclusive(self):
        sender = self.sender()
        if sender is self.chk_video_only and self.chk_video_only.isChecked():
            self.chk_audio_only.setChecked(False)
        elif sender is self.chk_audio_only and self.chk_audio_only.isChecked():
            self.chk_video_only.setChecked(False)

    def _toggle_clip_inputs(self):
        clip_mode = self.radio_clip.isChecked()
        self.start_edit.setEnabled(clip_mode)
        self.end_edit.setEnabled(clip_mode)

    # Actions
    def fetch_formats(self):
        url = self.url_edit.text().strip()
        if not url:
            QMessageBox.warning(self, "Missing URL", "Please paste a video URL.")
            return
        self.save_state()
        self.format_combo.clear()
        self.formats_all = []
        self.progress.setValue(0)
        self.log.clear()
        self.append_log("Fetching formats…")
        self.format_combo.setDisabled(True)
        self.fetch_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.download_btn.setEnabled(False)
        self.ffetch = FormatFetcher(url)
        self.ffetch.progress.connect(self.append_log)
        self.ffetch.done.connect(self._formats_ready)
        self.ffetch.error.connect(self._fetch_error)
        self.ffetch.start()

    def _fetch_error(self, msg: str):
        self.fetch_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        self.download_btn.setEnabled(True)
        self.format_combo.setDisabled(True)
        self.append_log(msg)
        QMessageBox.critical(self, "Fetch Error", msg)

    def _formats_ready(self, info: dict, prepared: list):
        self.fetch_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        self.download_btn.setEnabled(True)
        self.info_json = info
        self.formats_all = prepared
        self.populate_formats()
        title = info.get("title", "video")
        self.append_log(f"Formats ready for: {title}")

    def populate_formats(self):
        self.format_combo.clear()
        if not self.formats_all:
            self.format_combo.addItem("No formats found", {"format_id": ""})
            self.format_combo.setDisabled(True)
            return
        vonly = self.chk_video_only.isChecked()
        aonly = self.chk_audio_only.isChecked()
        if not aonly:
            self.format_combo.addItem("AUTO — best progressive MP4, else fallback (recommended)", "AUTO")
        for rec in self.formats_all:
            vcodec = rec.get("vcodec", "none")
            acodec = rec.get("acodec", "none")
            if vonly and not (vcodec != "none" and acodec == "none"):
                continue
            if aonly and not (acodec != "none" and vcodec == "none"):
                continue
            label = rec["label"]
            fid = rec["format_id"]
            self.format_combo.addItem(label, fid)
        self.format_combo.setEnabled(True)
        idx_auto = self.format_combo.findData("AUTO")
        if idx_auto >= 0:
            self.format_combo.setCurrentIndex(idx_auto)
            return
        best_idx = 0
        best_score = -1
        for i in range(self.format_combo.count()):
            fid = self.format_combo.itemData(i)
            label = self.format_combo.itemText(i)
            score = 0
            if "AV" in label:
                score += 50
            if "MP4" in label or "| MP4" in label:
                score += 20
            m = re.search(r"(\d{3,4})p", label)
            if m:
                try:
                    score += int(m.group(1))
                except Exception:
                    pass
            if score > best_score:
                best_score = score
                best_idx = i
        self.format_combo.setCurrentIndex(best_idx)

    def pick_output_dir(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Output Folder", self.out_dir_edit.text() or os.path.expanduser("~/Downloads"))
        if folder:
            self.out_dir_edit.setText(folder)

    def download_clip(self):
        url = self.url_edit.text().strip()
        if not url:
            QMessageBox.warning(self, "Missing URL", "Please paste a video URL.")
            return
        out_dir = self.out_dir_edit.text().strip() or os.path.expanduser("~/Downloads")
        if not os.path.isdir(out_dir):
            QMessageBox.warning(self, "Invalid Folder", "Please select a valid output folder.")
            return
        start = self.start_edit.text().strip()
        end = self.end_edit.text().strip()
        try:
            s_sec = parse_hhmmss(start)
            e_sec = parse_hhmmss(end)
            if e_sec <= s_sec:
                QMessageBox.warning(self, "Invalid Time", "End time must be greater than start time.")
                return
        except Exception as e:
            QMessageBox.warning(self, "Invalid Time", str(e))
            return
        safe_start = start.replace(":", "-")
        safe_end = end.replace(":", "-")
        data = self.format_combo.currentData()
        if not data:
            QMessageBox.warning(self, "No Format", "Please fetch formats and select one.")
            return
        if not data:
           QMessageBox.warning(self, "No Format", "Please fetch formats and select one.")
           return
        format_id = data  # data here is supposed to be a string like "AUTO" or format_id

        container = self.container_combo.currentText()
        title = self.info_json.get("title", "video")
        self.save_state()
        self.progress.setValue(0)
        self.log.clear()
        self.append_log("Starting download…")
        self.fetch_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.download_btn.setEnabled(False)
        self.downloader = Downloader(
            url=url,
            format_id=format_id,
            out_dir=out_dir,
            container=container,
            title=title,
            full_video=self.radio_full.isChecked(),
            clip_start=start,
            clip_end=end
        )
        self.downloader.log.connect(self.append_log)
        self.downloader.percent.connect(self.progress.setValue)
        self.downloader.done.connect(self._download_done)
        self.downloader.start()

    def _download_done(self, ok: bool, path: str):
        self.fetch_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        self.download_btn.setEnabled(True)
        if ok:
            QMessageBox.information(self, "Done", f"Clip saved:\n{path}")
        else:
            last_lines = self.log.toPlainText().strip().splitlines()[-10:]
            details = "\n".join(last_lines) if last_lines else "Unknown error."
            QMessageBox.critical(self, "Failed", "Clip download failed. Check the log for details.\n\n" + details)

# -------------------------
# Run
# -------------------------
if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = ClipDownloader()
    win.show()
    sys.exit(app.exec())
