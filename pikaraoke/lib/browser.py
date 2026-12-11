"""Browser utilities for launching the splash screen."""

import logging
import os
import shutil
import subprocess
import threading
import time
import webbrowser
from typing import TYPE_CHECKING

import psutil

from pikaraoke.lib import window_state
from pikaraoke.lib.get_platform import (
    get_data_directory,
    is_linux,
    is_macos,
    is_windows,
)

if TYPE_CHECKING:
    from pikaraoke.karaoke import Karaoke


class Browser:
    def __init__(
        self,
        karaoke: "Karaoke",
        window_size: str | None = None,
        external_monitor: bool = False,
        quit_on_close: bool = False,
    ):
        """Initialize the browser with the splash screen in kiosk mode.

        Args:
            karaoke: Karaoke instance with URL and platform configuration.
            window_size: Optional window geometry as "width,height" string.
            external_monitor: If True, position window on external monitor.
        """
        self.karaoke = karaoke
        self.window_size = window_size
        self.external_monitor = external_monitor
        self.quit_on_close = quit_on_close
        self.browser_process: subprocess.Popen | None = None
        self.browser_profile_dir = os.path.join(get_data_directory(), "browser_profile")
        self.window_state_path = os.path.join(get_data_directory(), "window_state.json")
        # Loopback literal, not localhost (which can resolve to ::1, unserved by the
        # IPv4 bind), so the window survives an address change.
        self.splash_url = f"http://127.0.0.1:{self.karaoke.port}/splash"

    def launch_splash_screen(self) -> subprocess.Popen | None:
        """Launch the browser with the splash screen in kiosk mode.

        Uses a persistent user data directory to ensure kiosk flags are respected
        even if another browser instance is running, and to preserve cookies
        (such as user name) across restarts. Supports Chrome, Chromium, and Edge
        on Windows, Linux, and macOS.
        """
        logging.debug(f"Launching splash screen: {self.splash_url}")

        suppress_logs = int(self.karaoke.log_level) > logging.DEBUG
        stdout_dest = subprocess.DEVNULL if suppress_logs else None
        stderr_dest = subprocess.DEVNULL if suppress_logs else None

        # Browser candidates ordered by preference (Chrome/Chromium/Edge only)
        candidates = []

        if is_windows():
            prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
            prog_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
            local_app_data = os.environ.get("LOCALAPPDATA", r"C:\Users\Default\AppData\Local")

            candidates.extend(
                [
                    os.path.join(prog_files, r"Google\Chrome\Application\chrome.exe"),
                    os.path.join(prog_files_x86, r"Google\Chrome\Application\chrome.exe"),
                    os.path.join(local_app_data, r"Google\Chrome\Application\chrome.exe"),
                    os.path.join(prog_files, r"Microsoft\Edge\Application\msedge.exe"),
                    os.path.join(prog_files_x86, r"Microsoft\Edge\Application\msedge.exe"),
                ]
            )
        elif is_linux():
            candidates.extend(
                [
                    "chromium-browser",
                    "chromium",
                    "google-chrome",
                    "chrome",
                ]
            )
        elif is_macos():
            candidates.extend(
                [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                ]
            )

        # Find first available browser binary
        browser_executable = None
        for path in candidates:
            if os.path.isabs(path):
                if os.path.exists(path):
                    browser_executable = path
                    break
            elif shutil.which(path):
                browser_executable = shutil.which(path)
                break

        # Launch with Chromium flags if browser found
        if browser_executable:
            cmd = [browser_executable]

            # Use a persistent profile on desktop platforms to ensure flags are respected
            # even if Chrome is already open and to preserve cookies (user name).
            # Skip on Pi (dedicated kiosk device uses default profile).
            if not self.karaoke.is_raspberry_pi:
                cmd.append(f"--user-data-dir={self.browser_profile_dir}")

            placement = self._opening_placement() if self.window_size else None
            if self.window_size:
                # Windowed mode: use --app for minimal UI, --new-window to ensure sizing works
                cmd.append("--new-window")
                if placement is None:
                    cmd.append(f"--window-size={self.window_size}")
                else:
                    cmd.append(f"--window-size={placement.width},{placement.height}")
                    cmd.append(f"--window-position={placement.x},{placement.y}")
                    if placement.mode == "maximized":
                        cmd.append("--start-maximized")
                    elif placement.mode == "fullscreen":
                        cmd.append("--start-fullscreen")
                cmd.append(f"--app={self.splash_url}")
            else:
                cmd.append("--kiosk")

            # Flags to bypass interactions and errors
            cmd.extend(
                [
                    "--autoplay-policy=no-user-gesture-required",
                    "--no-user-gesture-required",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-infobars",
                    "--disable-session-crashed-bubble",
                    "--disable-translate",
                    "--disable-restore-session-state",
                    "--disable-background-networking",
                    "--check-for-update-interval=31536000",
                    "--password-store=basic",
                    # The TV window is often covered by the operator's window; without
                    # these Chromium freezes its timers and animation frames, so pause
                    # and skip would not land until the window got focus back.
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-background-timer-throttling",
                ]
            )

            if placement is not None:
                pass  # position already set from the remembered placement
            elif self.external_monitor:
                cmd.append("--window-position=2000,0")
            else:
                cmd.append("--window-position=0,0")

            # Pi optimizations
            if self.karaoke.is_raspberry_pi:
                cmd.append("--disable-dev-shm-usage")

            # URL must be last argument for --kiosk mode
            if not self.window_size:
                cmd.append(self.splash_url)

            logging.debug(f"Browser command: {' '.join(cmd)}")
            try:
                self.browser_process = subprocess.Popen(cmd, stdout=stdout_dest, stderr=stderr_dest)
                if self.quit_on_close:
                    self._quit_when_window_closes(self.browser_process)
                if is_windows():
                    # Palco Livre icon on the taskbar instead of Chrome's.
                    from pikaraoke.lib.win_window import brand_windows_of_process

                    ico = os.path.join(
                        os.path.dirname(os.path.dirname(__file__)), "static", "icons", "logo.ico"
                    )
                    if os.path.isfile(ico):
                        brand_windows_of_process(self.browser_process.pid, ico)
                    if placement is not None:
                        from pikaraoke.lib.win_window import keep_window_placement

                        keep_window_placement(
                            self.browser_process.pid,
                            placement,
                            lambda state: window_state.save(self.window_state_path, state),
                        )
            except OSError as e:
                logging.error(f"Failed to launch browser subprocess: {e}")
        else:
            # Fallback: System default browser (without confirm=false since user can interact)
            try:
                logging.warning("No Kiosk-capable browser found. Opening system default.")
                webbrowser.open(self.splash_url, new=1, autoraise=True)
            except webbrowser.Error as e:
                logging.error(f"Error opening system browser: {e}")

    def _opening_placement(self) -> "window_state.WindowState | None":
        """Where the windowed splash opens: centred, or as it was left. Windows only."""
        if not is_windows():
            return None
        try:
            from pikaraoke.lib.win_window import work_areas

            areas = work_areas()
        except OSError as exc:
            logging.debug(f"Could not read the screens, using the default placement: {exc}")
            return None
        if not areas:
            return None
        return window_state.choose(
            window_state.load(self.window_state_path),
            window_state.parse_size(self.window_size),
            areas,
        )

    def _profile_in_use(self) -> bool:
        """True while any browser process still runs on this app's own profile."""
        needle = self.browser_profile_dir.lower()
        for proc in psutil.process_iter(["cmdline"]):
            try:
                if any(needle in arg.lower() for arg in proc.info["cmdline"] or []):
                    return True
            except psutil.Error:
                continue
        return False

    def _quit_when_window_closes(self, process: subprocess.Popen) -> None:
        """Stop PiKaraoke once the user closes the splash window.

        A browser that hands the window to an instance already running on the same
        profile (left over from before an update, say) exits at once while the window
        lives on in that instance; so the window counts as open until no process uses
        the profile any more, not just until the one launched here ends.
        """
        started = time.monotonic()

        def watch() -> None:
            while self.browser_process is process:
                time.sleep(2)
                if time.monotonic() - started < 8:
                    continue
                if process.poll() is None or self._profile_in_use():
                    continue
                logging.info("Splash window closed: exiting")
                self.karaoke.stop()
                return

        threading.Thread(target=watch, daemon=True, name="quit-on-close").start()

    def close(self):
        """Close the browser process and all child processes."""
        if self.browser_process is not None:
            logging.info(f"Terminating browser process {self.browser_process.pid}")
            if is_windows():
                # Signal main process to close (allows Chrome to save cookies)
                subprocess.call(
                    ["taskkill", "/PID", str(self.browser_process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                # Give Chrome time to save cookies and shut down gracefully
                time.sleep(1)
                # Force kill any remaining child processes
                subprocess.call(
                    ["taskkill", "/F", "/T", "/PID", str(self.browser_process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                self.browser_process.terminate()

            self.browser_process.wait()
            self.browser_process = None
        else:
            logging.warning("Browser opened via system default cannot be closed by PiKaraoke.")
