"""Install the Python helper and create its Windows shortcut."""

import os
import subprocess
import sys
import venv
from pathlib import Path


def create_shortcut(project, interpreter):
    script = r"""
        $ErrorActionPreference = 'Stop'
        $root = $env:TUYA_INSTALL_PROJECT
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($env:TUYA_INSTALL_SHORTCUT)
        $shortcut.TargetPath = $env:TUYA_INSTALL_INTERPRETER
        $shortcut.Arguments = '-B "' + (Join-Path $root 'launcher.pyw') + '"'
        $shortcut.WorkingDirectory = $root
        $shortcut.IconLocation = $env:TUYA_INSTALL_INTERPRETER + ',0'
        $shortcut.Save()
    """
    shortcut = project / "Запустить.lnk"
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=dict(
            os.environ,
            TUYA_INSTALL_PROJECT=str(project),
            TUYA_INSTALL_SHORTCUT=str(shortcut),
            TUYA_INSTALL_INTERPRETER=str(interpreter),
        ),
        check=True,
    )
    return shortcut


def main():
    if sys.platform != "win32" or sys.version_info < (3, 11):
        raise SystemExit("Установщик требует Windows и Python 3.11 или новее.")

    project = Path(__file__).resolve().parent
    environment = project / ".venv"
    python = environment / "Scripts" / "python.exe"
    pythonw = python.with_name("pythonw.exe")
    if not python.is_file():
        print("Создаём .venv", flush=True)
        venv.create(environment, with_pip=True)
    if not pythonw.is_file():
        raise SystemExit("В .venv отсутствует pythonw.exe. Пересоздайте окружение.")

    subprocess.run([python, "-c", "import tkinter"], check=True)
    print("Устанавливаем зависимости", flush=True)
    subprocess.run([
        python, "-m", "pip", "--disable-pip-version-check", "install",
        "-r", project / "requirements.txt",
    ], check=True)
    subprocess.run([python, "-B", "-c", "import web_helper"], cwd=project, check=True)

    shortcut = create_shortcut(project, pythonw)
    print(f"Готово. Откройте {shortcut.name}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Установка остановилась. Код ошибки {error.returncode}, подробности выше.") from None
