"""Start the Python helper and open the local Tuya panel in Chrome."""

import os
import subprocess
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

from web_helper import Runtime


def state_directory():
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home()) / "TuyaAutoSyncPython"


def claim_instance(path):
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    try:
        if path.stat().st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        stream.close()
        raise RuntimeError("Python-помощник уже запущен. Откройте панель из его окна.") from error
    return stream


def launch_browser(url):
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            executable = Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if executable.is_file():
                subprocess.Popen([str(executable), url])
                return
    if not webbrowser.open(url):
        raise RuntimeError("Не удалось открыть браузер.")


def main():
    window = tk.Tk()
    window.withdraw()
    try:
        directory = state_directory()
        with claim_instance(directory / "helper.lock"):
            runtime = Runtime(directory / "counter.json")
            runtime.start()
            try:
                window.title("Лампа Tuya · Тест Python")
                window.resizable(False, False)
                frame = ttk.Frame(window, padding=18)
                frame.grid()
                ttk.Label(frame, text="Python-помощник запущен").grid(row=0, column=0, columnspan=2, sticky="w")

                def open_panel():
                    try:
                        launch_browser(runtime.bootstrap_url)
                    except (OSError, RuntimeError) as error:
                        messagebox.showerror("Лампа Tuya", str(error), parent=window)

                ttk.Button(frame, text="Открыть панель", command=open_panel).grid(row=1, column=0, pady=(12, 0), padx=(0, 8))
                ttk.Button(frame, text="Остановить", command=window.quit).grid(row=1, column=1, pady=(12, 0))
                window.protocol("WM_DELETE_WINDOW", window.quit)
                window.deiconify()
                window.after(0, open_panel)
                window.mainloop()
                window.withdraw()
            finally:
                runtime.close()
    except (OSError, ValueError, RuntimeError) as error:
        messagebox.showerror("Лампа Tuya", str(error), parent=window)
    finally:
        window.destroy()


if __name__ == "__main__":
    main()
