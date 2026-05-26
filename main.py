#!/usr/bin/env python3
"""
xAI Voice Agent - Desktop GUI (PySide6)
"""

import asyncio
import base64
from datetime import datetime
from html import escape
import json
import os
import logging
from queue import Empty, Queue
import sys
from threading import Thread
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pyaudio
import websockets
from PySide6.QtCore import Qt, QThread, Signal, Slot, QTimer
from PySide6.QtGui import QFont, QIcon, QAction, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QTextEdit, QLabel, QStatusBar, QMenuBar, QDialog,
    QDialogButtonBox, QComboBox, QTextEdit as QTextEditSettings, QCheckBox,
    QListWidget, QListWidgetItem
)
from dotenv import load_dotenv
# =============================================================================
# LOGGING
# =============================================================================
logging.basicConfig(
    filename="/home/bionics/xai-voice-agent/voice_agent.log",
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    filemode="a"
)
logger = logging.getLogger("voice")
logger.info("=== APP STARTED ===")

# =============================================================================
# CONFIG
# =============================================================================

load_dotenv()
API_KEY = os.getenv("XAI_API_KEY")
if not API_KEY:
    print("ERROR: XAI_API_KEY not set in .env")
    sys.exit(1)

WS_URL = "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
SAMPLE_RATE = 24000
CHUNK_SIZE = 1024
VOICES = ["Eve", "Ara", "Leo", "Rex", "Sal"]
APP_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_PATH = os.path.join(APP_DIR, "conversations.json")

# =============================================================================
# AUDIO
# =============================================================================

@dataclass
class AudioHandler:
    pyaudio_instance: pyaudio.PyAudio = field(default_factory=pyaudio.PyAudio)
    mic_stream: Optional[pyaudio.Stream] = None
    speaker_stream: Optional[pyaudio.Stream] = None

    def start_microphone(self):
        self.mic_stream = self.pyaudio_instance.open(
            format=pyaudio.paInt16, channels=1, rate=SAMPLE_RATE,
            input=True, frames_per_buffer=CHUNK_SIZE
        )

    def start_speaker(self):
        self.speaker_stream = self.pyaudio_instance.open(
            format=pyaudio.paInt16, channels=1, rate=SAMPLE_RATE,
            output=True, frames_per_buffer=CHUNK_SIZE
        )

    def read_mic(self) -> Optional[bytes]:
        if self.mic_stream:
            try:
                return self.mic_stream.read(CHUNK_SIZE, exception_on_overflow=False)
            except:
                return None
        return None

    def play(self, pcm: bytes):
        if self.speaker_stream:
            try:
                self.speaker_stream.write(pcm)
            except:
                pass

    def stop_playback(self):
        if self.speaker_stream:
            try:
                self.speaker_stream.stop_stream()
                self.speaker_stream.start_stream()
            except:
                pass

    def close(self):
        if self.mic_stream:
            self.mic_stream.stop_stream()
            self.mic_stream.close()
        if self.speaker_stream:
            self.speaker_stream.stop_stream()
            self.speaker_stream.close()
        self.pyaudio_instance.terminate()


# =============================================================================
# WEBSOCKET WORKER
# =============================================================================

class VoiceWorker(QThread):
    connected = Signal()
    session_ready = Signal()
    user_transcript = Signal(str)
    assistant_delta = Signal(str)
    assistant_done = Signal()
    usage_update = Signal(dict)
    error = Signal(str)
    speech_started = Signal()

    def __init__(self, voice="Eve", instructions=""):
        super().__init__()
        self.voice = voice
        self.instructions = instructions
        self.audio = AudioHandler()
        self.ws = None
        self.running = True
        self.session_ready_flag = False
        self.loop = None
        self.response_active = False
        self.discard_current_response = False

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._run())

    async def _run(self):
        self.audio.start_speaker()
        self.audio.start_microphone()

        try:
            headers = {"Authorization": f"Bearer {API_KEY}"}
            self.ws = await websockets.connect(
                WS_URL,
                extra_headers=headers,
                ping_interval=None,
            )
            self.connected.emit()

            # Send session config
            config = {
                "type": "session.update",
                "session": {
                    "voice": self.voice,
                    "instructions": self.instructions or "You are a helpful voice assistant.",
                    "turn_detection": {"type": "server_vad"},
                    "input_audio_transcription": {"model": "grok-2-audio"},
                    "tools": [{"type": "web_search"}, {"type": "x_search"}],
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE}},
                        "output": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE}},
                    },
                },
            }
            await self.ws.send(json.dumps(config))

            # Start mic task
            asyncio.create_task(self._mic_loop())

            # Event loop
            async for message in self.ws:
                if not self.running:
                    break
                await self._handle_message(message)

        except Exception as e:
            self.error.emit(str(e))
        finally:
            self.audio.close()

    async def _mic_loop(self):
        while self.running and self.ws:
            if self.session_ready_flag:
                chunk = self.audio.read_mic()
                if chunk:
                    b64 = base64.b64encode(chunk).decode()
                    await self.ws.send(json.dumps({
                        "type": "input_audio_buffer.append",
                        "audio": b64
                    }))
            await asyncio.sleep(0.01)

    async def _handle_message(self, message):
        try:
            event = json.loads(message)
        except:
            return

        t = event.get("type")

        if t == "session.updated":
            self.session_ready_flag = True
            self.session_ready.emit()

        elif t == "input_audio_buffer.speech_started":
            await self._interrupt_response()
            self.speech_started.emit()
            self.audio.stop_playback()

        elif t == "conversation.item.input_audio_transcription.completed":
            self.user_transcript.emit(event.get("transcript", ""))

        elif t == "response.created":
            self.response_active = True
            self.discard_current_response = False

        elif t == "response.output_audio.delta":
            if self.discard_current_response:
                return
            pcm = base64.b64decode(event.get("delta", ""))
            self.audio.play(pcm)

        elif t == "response.output_audio_transcript.delta":
            if self.discard_current_response:
                return
            self.assistant_delta.emit(event.get("delta", ""))

        elif t == "response.output_audio_transcript.done":
            if not self.discard_current_response:
                self.assistant_done.emit()

        elif t == "response.done":
            self.response_active = False
            response = event.get("response", {})
            usage = response.get("usage") or event.get("usage")
            if usage:
                payload = dict(usage)
                payload["_response_id"] = response.get("id") or event.get("response_id", "")
                logger.info(f"USAGE_UPDATE: {payload}")
                self.usage_update.emit(payload)
            self.discard_current_response = False

        elif t == "error":
            self.error.emit(event.get("message", "Unknown error"))

    async def _interrupt_response(self):
        if not self.ws or not self.response_active:
            return

        self.discard_current_response = True
        try:
            await self.ws.send(json.dumps({"type": "response.cancel"}))
            logger.info("RESPONSE_CANCEL_SENT")
        except Exception as e:
            logger.info(f"RESPONSE_CANCEL_FAILED: {e}")

    def stop(self):
        self.running = False
        if self.ws:
            asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop)


# =============================================================================
# SETTINGS DIALOG
# =============================================================================

class SettingsDialog(QDialog):
    def __init__(self, parent=None, voice="Eve", instructions=""):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(400)

        layout = QVBoxLayout(self)

        # Voice
        voice_layout = QHBoxLayout()
        voice_layout.addWidget(QLabel("Voice:"))
        self.voice_combo = QComboBox()
        self.voice_combo.addItems(VOICES)
        self.voice_combo.setCurrentText(voice)
        voice_layout.addWidget(self.voice_combo)
        layout.addLayout(voice_layout)

        # Instructions
        layout.addWidget(QLabel("Instructions:"))
        self.instructions_edit = QTextEditSettings()
        self.instructions_edit.setPlainText(instructions)
        self.instructions_edit.setMinimumHeight(120)
        layout.addWidget(self.instructions_edit)

        # Buttons
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_values(self):
        return self.voice_combo.currentText(), self.instructions_edit.toPlainText()


# =============================================================================
# MAIN WINDOW
# =============================================================================

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("xAI Voice Agent")
        self.setMinimumSize(700, 600)
        self.resize(800, 700)

        self.worker: Optional[VoiceWorker] = None
        self.current_assistant_text = ""
        self.current_user_text = ""
        self._user_message_open = False
        self._new_user_turn = True
        self.conversations = []
        self.current_conversation_id = None
        self._loading_history_selection = False
        self._counted_response_ids = set()
        self.current_voice = "Eve"
        self.current_instructions = "You are a helpful voice assistant. Keep responses concise."
        logger.info("SPEECH_STARTED -> new user turn")   # whether next user transcript should create a new line

        self._setup_ui()
        self._apply_dark_theme()
        self._load_conversations()

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)

        # Header
        header = QLabel("xAI Voice Agent")
        header.setFont(QFont("Segoe UI", 22, QFont.Bold))
        header.setAlignment(Qt.AlignCenter)
        layout.addWidget(header)

        # Status
        self.status_label = QLabel("Disconnected")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setStyleSheet("color: #888; font-size: 14px;")
        layout.addWidget(self.status_label)

        body_layout = QHBoxLayout()
        body_layout.setSpacing(14)
        layout.addLayout(body_layout, 1)

        # Conversation history
        sidebar = QWidget()
        sidebar.setFixedWidth(220)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(10)

        history_label = QLabel("History")
        history_label.setFont(QFont("Segoe UI", 13, QFont.Bold))
        sidebar_layout.addWidget(history_label)

        self.new_dialogue_button = QPushButton("New Dialogue")
        self.new_dialogue_button.setMinimumHeight(38)
        self.new_dialogue_button.clicked.connect(lambda: self.new_dialogue(restart_session=True))
        sidebar_layout.addWidget(self.new_dialogue_button)

        self.history_list = QListWidget()
        self.history_list.currentItemChanged.connect(self.on_history_selection_changed)
        sidebar_layout.addWidget(self.history_list, 1)

        self.usage_label = QLabel("Tokens\n0 total\nIn 0 / Out 0")
        self.usage_label.setStyleSheet("""
            QLabel {
                background-color: #1e1e1e;
                border: 1px solid #333;
                border-radius: 8px;
                color: #bbb;
                padding: 10px;
                font-size: 12px;
            }
        """)
        sidebar_layout.addWidget(self.usage_label)
        body_layout.addWidget(sidebar)

        conversation_panel = QWidget()
        conversation_layout = QVBoxLayout(conversation_panel)
        conversation_layout.setContentsMargins(0, 0, 0, 0)
        conversation_layout.setSpacing(15)

        # Transcript
        self.transcript = QTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setFont(QFont("Segoe UI", 13))
        self.transcript.setStyleSheet("""
            QTextEdit {
                background-color: #1e1e1e;
                border: 1px solid #333;
                border-radius: 8px;
                padding: 12px;
            }
        """)
        conversation_layout.addWidget(self.transcript, 1)

        # Mic Button
        self.mic_button = QPushButton("🎤  Start Talking")
        self.mic_button.setMinimumHeight(70)
        self.mic_button.setFont(QFont("Segoe UI", 16, QFont.Bold))
        self.mic_button.setStyleSheet("""
            QPushButton {
                background-color: #2563eb;
                color: white;
                border-radius: 12px;
            }
            QPushButton:hover { background-color: #1d4ed8; }
            QPushButton:pressed { background-color: #1e40af; }
        """)
        self.mic_button.clicked.connect(self.toggle_connection)
        conversation_layout.addWidget(self.mic_button)
        body_layout.addWidget(conversation_panel, 1)

        # Status bar
        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Ready")

        # Menu
        menubar = self.menuBar()
        settings_menu = menubar.addMenu("Settings")
        settings_action = QAction("Voice & Instructions", self)
        settings_action.triggered.connect(self.open_settings)
        settings_menu.addAction(settings_action)

    def _apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow { background-color: #121212; }
            QLabel { color: #ddd; }
            QStatusBar { background: #1e1e1e; color: #888; }
            QListWidget {
                background-color: #1e1e1e;
                border: 1px solid #333;
                border-radius: 8px;
                color: #ddd;
                padding: 6px;
            }
            QListWidget::item {
                border-radius: 6px;
                padding: 8px;
            }
            QListWidget::item:selected {
                background-color: #2563eb;
                color: white;
            }
        """)

    def _load_conversations(self):
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.conversations = data if isinstance(data, list) else []
        except FileNotFoundError:
            self.conversations = []
        except Exception as e:
            logger.info(f"HISTORY_LOAD_FAILED: {e}")
            self.conversations = []

        self.conversations = [c for c in self.conversations if isinstance(c, dict)]
        if not self.conversations:
            self.new_dialogue(save=False)
        else:
            self._refresh_history_list(select_id=self.conversations[-1].get("id"))
            self.current_conversation_id = self.conversations[-1].get("id")
            self._render_current_conversation()
            self._refresh_usage_label()

    def _save_conversations(self):
        try:
            with open(HISTORY_PATH, "w", encoding="utf-8") as f:
                json.dump(self.conversations, f, indent=2)
        except Exception as e:
            logger.info(f"HISTORY_SAVE_FAILED: {e}")

    def _current_conversation(self):
        for conversation in self.conversations:
            if conversation.get("id") == self.current_conversation_id:
                return conversation
        return None

    def _new_conversation(self):
        now = datetime.now()
        return {
            "id": now.strftime("%Y%m%d-%H%M%S-%f"),
            "title": "New dialogue",
            "created_at": now.isoformat(timespec="seconds"),
            "updated_at": now.isoformat(timespec="seconds"),
            "messages": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        }

    def _refresh_history_list(self, select_id=None):
        self._loading_history_selection = True
        self.history_list.clear()
        selected_row = 0

        for index, conversation in enumerate(self.conversations):
            title = conversation.get("title") or "New dialogue"
            total = conversation.get("usage", {}).get("total_tokens", 0)
            item = QListWidgetItem(f"{title}\n{total} tokens")
            item.setData(Qt.UserRole, conversation.get("id"))
            self.history_list.addItem(item)
            if conversation.get("id") == select_id:
                selected_row = index

        if self.history_list.count():
            self.history_list.setCurrentRow(selected_row)
        self._loading_history_selection = False

    def _refresh_current_history_item(self):
        conversation = self._current_conversation()
        if not conversation:
            return

        for index in range(self.history_list.count()):
            item = self.history_list.item(index)
            if item.data(Qt.UserRole) == self.current_conversation_id:
                title = conversation.get("title") or "New dialogue"
                total = conversation.get("usage", {}).get("total_tokens", 0)
                item.setText(f"{title}\n{total} tokens")
                break

    def _refresh_usage_label(self):
        conversation = self._current_conversation()
        usage = (conversation or {}).get("usage", {})
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        total_tokens = usage.get("total_tokens", input_tokens + output_tokens)
        self.usage_label.setText(f"Tokens\n{total_tokens} total\nIn {input_tokens} / Out {output_tokens}")
        self.statusBar().showMessage(f"Dialogue tokens: {total_tokens}")

    def _message_html(self, role, text):
        label = "You" if role == "user" else "Grok"
        color = "#93c5fd" if role == "user" else "#86efac"
        safe_text = escape(text).replace("\n", "<br>")
        return f"<p><b style='color:{color}'>{label}:</b> {safe_text}</p>"

    def _render_current_conversation(self):
        conversation = self._current_conversation()
        if not conversation:
            self.transcript.clear()
            return

        html = "".join(
            self._message_html(message.get("role"), message.get("text", ""))
            for message in conversation.get("messages", [])
        )
        self.transcript.setHtml(html)
        cursor = self.transcript.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.transcript.setTextCursor(cursor)

    def _touch_current_conversation(self):
        conversation = self._current_conversation()
        if conversation:
            conversation["updated_at"] = datetime.now().isoformat(timespec="seconds")

    def _retitle_current_conversation(self, text):
        conversation = self._current_conversation()
        if not conversation or conversation.get("title") != "New dialogue":
            return

        title = text.strip()
        if len(title) > 32:
            title = title[:29].rstrip() + "..."
        conversation["title"] = title or "New dialogue"

    def new_dialogue(self, save=True, restart_session=False):
        was_running = bool(self.worker and self.worker.isRunning())
        if restart_session and was_running:
            self.disconnect_agent()

        self.current_assistant_text = ""
        self.current_user_text = ""
        self._user_message_open = False
        self._new_user_turn = True
        self._counted_response_ids = set()

        conversation = self._new_conversation()
        self.conversations.append(conversation)
        self.current_conversation_id = conversation["id"]
        self._refresh_history_list(select_id=self.current_conversation_id)
        self._render_current_conversation()
        self._refresh_usage_label()
        if save:
            self._save_conversations()
        if restart_session and was_running:
            self.connect_agent()

    def on_history_selection_changed(self, current, previous):
        if self._loading_history_selection or not current:
            return
        conversation_id = current.data(Qt.UserRole)
        if conversation_id == self.current_conversation_id:
            return
        self.current_conversation_id = conversation_id
        self.current_assistant_text = ""
        self.current_user_text = ""
        self._user_message_open = False
        self._new_user_turn = True
        self._counted_response_ids = set()
        self._render_current_conversation()
        self._refresh_usage_label()

    def toggle_connection(self):
        if self.worker and self.worker.isRunning():
            self.disconnect_agent()
        else:
            self.connect_agent()

    def connect_agent(self):
        self.mic_button.setText("⏹  Stop")
        self.mic_button.setStyleSheet("""
            QPushButton { background-color: #dc2626; color: white; border-radius: 12px; }
            QPushButton:hover { background-color: #b91c1c; }
        """)
        self.status_label.setText("Connecting...")
        self.status_label.setStyleSheet("color: #f59e0b; font-size: 14px;")

        self.worker = VoiceWorker(self.current_voice, self.current_instructions)
        self.worker.connected.connect(self.on_connected)
        self.worker.session_ready.connect(self.on_session_ready)
        self.worker.user_transcript.connect(self.on_user_transcript)
        self.worker.assistant_delta.connect(self.on_assistant_delta)
        self.worker.assistant_done.connect(self.on_assistant_done)
        self.worker.usage_update.connect(self.on_usage_update)
        self.worker.speech_started.connect(self.on_speech_started)
        self.worker.error.connect(self.on_error)
        self.worker.start()

    def disconnect_agent(self):
        if self.worker:
            self.worker.stop()
            self.worker.wait(2000)
        self._reset_ui()

    def on_connected(self):
        self.status_label.setText("Connected — waiting for session...")

    def on_session_ready(self):
        self.status_label.setText("🟢 Listening — start speaking")
        self.status_label.setStyleSheet("color: #22c55e; font-size: 14px;")

    def on_user_transcript(self, text: str):
        text = " ".join(text.split())
        logger.info(f"USER_TRANSCRIPT: {repr(text)} | new_turn={self._new_user_turn}")
        if not text:
            return

        conversation = self._current_conversation()
        if not conversation:
            self.new_dialogue()
            conversation = self._current_conversation()

        # The realtime API can send increasingly complete transcripts for one
        # spoken turn. Keep one user line open and replace it with the best text.
        if self._user_message_open:
            if text == self.current_user_text:
                return
            if len(text) < len(self.current_user_text) and self.current_user_text.startswith(text):
                return
            messages = conversation.setdefault("messages", [])
            if messages and messages[-1].get("role") == "user":
                messages[-1]["text"] = text
            else:
                messages.append({"role": "user", "text": text})
        else:
            conversation.setdefault("messages", []).append({"role": "user", "text": text})
            self._user_message_open = True

        self.current_user_text = text
        self._new_user_turn = False
        self._retitle_current_conversation(text)
        self._touch_current_conversation()
        self._render_current_conversation()
        self._refresh_current_history_item()
        self._refresh_usage_label()
        self._save_conversations()

    def on_assistant_delta(self, text: str):
        logger.info(f"ASSISTANT_DELTA: {repr(text)} | current_len={len(self.current_assistant_text)}")
        conversation = self._current_conversation()
        if not conversation:
            self.new_dialogue()
            conversation = self._current_conversation()
        messages = conversation.setdefault("messages", [])

        if not self.current_assistant_text:
            # First chunk — create new message
            self._user_message_open = False
            self.current_assistant_text = text
            messages.append({"role": "assistant", "text": text})
        else:
            self.current_assistant_text += text
            if messages and messages[-1].get("role") == "assistant":
                messages[-1]["text"] = self.current_assistant_text
            else:
                messages.append({"role": "assistant", "text": self.current_assistant_text})
        self._touch_current_conversation()
        self._render_current_conversation()
        self._save_conversations()

    def on_assistant_done(self):
        self.current_assistant_text = ""
        self._user_message_open = False
        self._touch_current_conversation()
        self._render_current_conversation()
        self._save_conversations()

    def on_usage_update(self, usage: dict):
        conversation = self._current_conversation()
        if not conversation:
            return

        response_id = usage.get("_response_id")
        if response_id:
            counted = conversation.setdefault("counted_response_ids", [])
            if response_id in counted:
                return
            counted.append(response_id)

        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (input_tokens + output_tokens))

        current_usage = conversation.setdefault(
            "usage", {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        )
        current_usage["input_tokens"] = current_usage.get("input_tokens", 0) + input_tokens
        current_usage["output_tokens"] = current_usage.get("output_tokens", 0) + output_tokens
        current_usage["total_tokens"] = current_usage.get("total_tokens", 0) + total_tokens
        self._touch_current_conversation()
        self._refresh_usage_label()
        self._refresh_current_history_item()
        self._save_conversations()

    def on_speech_started(self):
        self.status_label.setText("🗣️  Listening to you...")
        self._new_user_turn = True
        self.current_assistant_text = ""
        self.current_user_text = ""
        self._user_message_open = False
        self._touch_current_conversation()
        self._save_conversations()
        logger.info("SPEECH_STARTED -> new user turn")

    def on_error(self, msg: str):
        self.transcript.append(f"<font color='#ef4444'>Error: {msg}</font>")
        self._reset_ui()

    def _reset_ui(self):
        self.mic_button.setText("🎤  Start Talking")
        self.mic_button.setStyleSheet("""
            QPushButton { background-color: #2563eb; color: white; border-radius: 12px; }
            QPushButton:hover { background-color: #1d4ed8; }
        """)
        self.status_label.setText("Disconnected")
        self.status_label.setStyleSheet("color: #888; font-size: 14px;")
        self.worker = None

    def open_settings(self):
        dlg = SettingsDialog(self, self.current_voice, self.current_instructions)
        if dlg.exec():
            self.current_voice, self.current_instructions = dlg.get_values()

    def closeEvent(self, event):
        if self.worker:
            self.worker.stop()
        event.accept()


# =============================================================================
# MAIN
# =============================================================================

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("xAI Voice Agent")

    window = MainWindow()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
