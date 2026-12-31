import threading
from typing import Any, Callable, Optional

from dictation.config import AppConfig

try:
    import pystray
    from PIL import Image, ImageDraw

    HAS_TRAY = True
except ImportError:
    pystray = None
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    HAS_TRAY = False

_DEFAULT_CONFIG = AppConfig()


class TrayIndicator:
    COLOR_IDLE_IT = "#22c55e"
    COLOR_IDLE_EN = "#2563eb"
    COLOR_RECORDING = "#ef4444"
    COLOR_TRANSCRIBING = "#f59e0b"

    def __init__(
        self,
        short_label: str,
        long_label: str,
        lang_label: str,
        on_exit_callback: Optional[Callable[[], None]],
        mic_name: str = "",
        initial_lang: str = "it",
        config: AppConfig = _DEFAULT_CONFIG,
    ):
        self.short_label = short_label
        self.long_label = long_label
        self.lang_label = lang_label
        self.on_exit_callback = on_exit_callback
        self.mic_name = mic_name
        self.config = config
        self.language = initial_lang.lower()
        self.current_state = "idle"
        self._lock = threading.RLock()
        self._icon_cache: dict[str, Any] = {}
        self.icon: Optional[Any] = None
        self._enabled = HAS_TRAY and config.show_tray_icon

        if self._enabled:
            self._init_icon()

    def _get_cached_image(self, color: str) -> Any:
        img = self._icon_cache.get(color)
        if img is None:
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            draw.ellipse((6, 6, 58, 58), fill=color, outline="#ffffff", width=4)
            self._icon_cache[color] = img
        return img

    def _get_idle_color(self) -> str:
        return self.COLOR_IDLE_EN if self.language == "en" else self.COLOR_IDLE_IT

    def _init_icon(self) -> None:
        initial_img = self._get_cached_image(self._get_idle_color())
        menu_items = [
            pystray.MenuItem(f"Whisper Dictation: Listening [{self.language.upper()}]", None, enabled=False),
            pystray.MenuItem(f"Hold (PTT): [{self.short_label}]", None, enabled=False),
            pystray.MenuItem(f"Toggle (Hands-Free): [{self.long_label}]", None, enabled=False),
            pystray.MenuItem(f"Switch Language IT/EN: [{self.lang_label}]", None, enabled=False),
            pystray.MenuItem(
                f"Hardware: {self.config.model_size} ({self.config.device} {self.config.compute_type})",
                None,
                enabled=False,
            ),
        ]
        if self.mic_name:
            menu_items.append(pystray.MenuItem(f"Mic: {self.mic_name}", None, enabled=False))
        menu_items.extend([
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", self._on_menu_exit),
        ])
        menu = pystray.Menu(*menu_items)
        self.icon = pystray.Icon(
            "whisper_dictation",
            initial_img,
            f"Whisper Dictation [{self.language.upper()}]: Listening [{self.short_label}] / [{self.long_label}]",
            menu,
        )

    def _on_menu_exit(self, icon, item) -> None:
        if self.on_exit_callback:
            self.on_exit_callback()

    def start(self) -> None:
        if self._enabled and self.icon:
            threading.Thread(target=self.icon.run, daemon=True).start()

    def set_language(self, language: str) -> None:
        with self._lock:
            self.language = language.lower()
            if self.current_state == "idle":
                self.set_state("idle")

    def set_state(self, state: str, detail: str = "") -> None:
        if not self._enabled or not self.icon:
            return
        with self._lock:
            self.current_state = state
            lang_tag = self.language.upper()
            idle_color = self._get_idle_color()
            try:
                if state == "recording":
                    self.icon.icon = self._get_cached_image(self.COLOR_RECORDING)
                    self.icon.title = f"Whisper Dictation [{lang_tag}]: RECORDING ({detail})..."
                elif state == "transcribing":
                    self.icon.icon = self._get_cached_image(self.COLOR_TRANSCRIBING)
                    self.icon.title = f"Whisper Dictation [{lang_tag}]: Transcribing on GPU..."
                else:
                    self.icon.icon = self._get_cached_image(idle_color)
                    self.icon.title = f"Whisper Dictation [{lang_tag}]: Listening [{self.short_label}] / [{self.long_label}]"
            except Exception:
                pass

    def stop(self) -> None:
        if self._enabled and self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass
