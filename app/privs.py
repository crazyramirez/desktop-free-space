"""Usuario real cuando la app se ejecuta como root (macOS y Linux).

Al abrir la app como administrador (con «Reiniciar como admin», con la opción «Abrir siempre como admin» o con
sudo desde la terminal) el proceso es root, pero lo que hay que analizar y limpiar es lo del usuario que la abrió:
su carpeta personal, su carpeta temporal, sus ajustes y su Papelera. Este módulo se importa antes que nada
(core lo importa en su primera línea) y deja HOME y TMPDIR apuntando a ese usuario.

No depende de ningún otro módulo de la app.
"""
from __future__ import annotations

import os
import sys

IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
USER_UID: int | None = None   # usuario real si se está como root «en su nombre»
USER_GID: int | None = None
USER_NAME = ""


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _setup() -> None:
    global USER_UID, USER_GID, USER_NAME
    if not IS_ROOT or os.name == "nt":
        return
    import pwd
    uid = _int(os.environ.get("DFS_USER_UID")) or _int(os.environ.get("SUDO_UID"))
    gid = _int(os.environ.get("DFS_USER_GID")) or _int(os.environ.get("SUDO_GID"))
    if not uid:  # root de verdad (no hay usuario detrás): nada que cambiar
        return
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return
    USER_UID, USER_GID, USER_NAME = uid, gid if gid is not None else pw.pw_gid, pw.pw_name
    home = os.environ.get("DFS_USER_HOME") or pw.pw_dir
    if os.path.isdir(home):
        os.environ["HOME"] = home
    tmp = os.environ.get("DFS_USER_TMPDIR", "")
    if not tmp and sys.platform == "darwin":
        # sudo borra TMPDIR: se pide la carpeta temporal del usuario (como root, sudo -u no pide contraseña)
        try:
            import subprocess
            tmp = subprocess.run(["sudo", "-n", "-u", USER_NAME, "/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:  # noqa: BLE001
            tmp = ""
    if tmp and os.path.isdir(tmp):
        os.environ["TMPDIR"] = tmp
    # Para las copias que se abran desde esta (reinicio por idioma, actualizaciones)
    os.environ["DFS_USER_UID"] = str(USER_UID)
    os.environ["DFS_USER_GID"] = str(USER_GID)
    os.environ["DFS_USER_HOME"] = os.environ.get("HOME", "")


_setup()


def elevated_for_user() -> bool:
    """True si somos root actuando en nombre de un usuario normal."""
    return IS_ROOT and USER_UID is not None


def fix_owner(path: str, recursive: bool = False) -> None:
    """Devuelve al usuario real lo que root crea en sus carpetas (ajustes, descargas...).
    Si no, la próxima vez que abra la app sin permisos no podría escribirlos."""
    if not elevated_for_user() or not path:
        return
    try:
        if recursive and os.path.isdir(path) and not os.path.islink(path):
            for root, dirs, files in os.walk(path):
                for n in dirs + files:
                    try:
                        os.lchown(os.path.join(root, n), USER_UID, USER_GID)
                    except OSError:
                        pass
        os.lchown(path, USER_UID, USER_GID)
    except OSError:
        pass


def as_user_cmd(cmd: list[str]) -> list[str]:
    """Orden para ejecutar como el usuario real (p. ej. leer sus preferencias de macOS)."""
    if elevated_for_user() and USER_NAME:
        return ["sudo", "-n", "-u", USER_NAME] + cmd
    return cmd
