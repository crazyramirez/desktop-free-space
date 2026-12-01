"""Lógica de Desktop Free Space: análisis de disco, categorías de limpieza y borrado seguro.

No depende de la interfaz gráfica, así que se puede probar por separado.
"""
from __future__ import annotations

import gc
import glob
import heapq
import json
import os
import re
import shutil
import stat
import string
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

import privs  # noqa: F401  (antes que nada: como root, HOME y TMPDIR vuelven a ser los del usuario real)
from i18n import T

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
OS_NAME = "Windows" if IS_WIN else "macOS" if IS_MAC else "Linux"

# Atributos de archivo de Windows
FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_ONLY = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

MODEL_EXTENSIONS = {
    ".gguf", ".ggml", ".safetensors", ".ckpt", ".pt", ".pth", ".onnx",
    ".h5", ".keras", ".tflite", ".pb", ".bin", ".mlmodel", ".pkl", ".npz",
}
MODEL_MIN_SIZE = 50 * 1024 * 1024  # 50 MB


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def human(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


HOME = os.path.expanduser("~")
LOCAL = env("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local"))
ROAMING = env("APPDATA", os.path.join(HOME, "AppData", "Roaming"))
PROGRAMDATA = env("PROGRAMDATA", r"C:\ProgramData")
WINDIR = env("WINDIR", r"C:\Windows")
SYSDRIVE = (env("SystemDrive", "C:") + os.sep) if IS_WIN else "/"
TEMP = env("TEMP", os.path.join(LOCAL, "Temp")) if IS_WIN else __import__("tempfile").gettempdir()
MAC_LIB = os.path.join(HOME, "Library")
XDG_CACHE = env("XDG_CACHE_HOME", os.path.join(HOME, ".cache"))
XDG_CONFIG = env("XDG_CONFIG_HOME", os.path.join(HOME, ".config"))
XDG_DATA = env("XDG_DATA_HOME", os.path.join(HOME, ".local", "share"))
PROGRAM_FILES = [p for p in {env("ProgramFiles", r"C:\Program Files"),
                             env("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                             env("ProgramW6432", r"C:\Program Files")} if p]


def norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def is_inside(path: str, parent: str) -> bool:
    p, q = norm(path), norm(parent)
    return p == q or p.startswith(q + os.sep)


def _entry_size(entry: os.DirEntry) -> tuple[int, bool]:
    """Devuelve (tamaño, es_enlace). Los archivos solo-nube de OneDrive cuentan 0."""
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return 0, False
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(st.st_mode):
        return 0, True
    if attrs & CLOUD_ONLY:
        return 0, False
    return st.st_size, False


def _is_link_dir(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        if hasattr(entry, "is_junction") and entry.is_junction():
            return True
        st = entry.stat(follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def dir_size(path: str, cancel: threading.Event | None = None) -> tuple[int, int]:
    """Tamaño total y número de archivos de una carpeta (sin seguir enlaces/junctions)."""
    if os.path.isfile(path):
        try:
            return os.path.getsize(path), 1
        except OSError:
            return 0, 0
    total = files = 0
    stack = [path]
    while stack:
        if cancel is not None and cancel.is_set():
            break
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not _is_link_dir(e):
                                stack.append(e.path)
                        else:
                            s, _ = _entry_size(e)
                            total += s
                            files += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return total, files


# --------------------------------------------------------------------------
# Discos
# --------------------------------------------------------------------------
@dataclass
class DriveInfo:
    path: str
    total: int
    used: int
    free: int

    @property
    def pct(self) -> float:
        return self.used / self.total if self.total else 0.0


def list_drives() -> list[DriveInfo]:
    roots: list[str] = []
    if IS_WIN:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if mask & (1 << i):
                root = f"{letter}:\\"
                dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
                if dtype in (2, 3, 4, 6):  # extraíble, fijo, red, RAM
                    roots.append(root)
    else:
        roots = _posix_mounts()
    out = []
    for r in roots:
        try:
            u = shutil.disk_usage(r)
            out.append(DriveInfo(r, u.total, u.used, u.free))
        except OSError:
            pass
    return out


REAL_FS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "zfs", "f2fs", "jfs", "reiserfs", "ntfs", "ntfs3",
           "fuseblk", "vfat", "exfat", "hfsplus", "apfs", "bcachefs"}


def _posix_mounts() -> list[str]:
    roots = ["/"]
    if IS_LINUX:
        try:
            with open("/proc/mounts", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    mnt, fs = parts[1].replace("\\040", " "), parts[2]
                    if fs in REAL_FS and mnt != "/" and not mnt.startswith(("/snap", "/boot", "/var/lib", "/run/user")):
                        roots.append(mnt)
        except OSError:
            pass
    elif IS_MAC:
        try:
            for e in os.scandir("/Volumes"):
                if e.is_dir() and not os.path.islink(e.path):
                    roots.append(e.path)
        except OSError:
            pass
    out, seen = [], set()
    for r in roots:
        try:
            st = os.stat(r)
            u = shutil.disk_usage(r)
        except OSError:
            continue
        key = (st.st_dev, u.total)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def system_files_info() -> list[tuple[str, str, int, str]]:
    if not IS_WIN:
        items = []
        swap_tip = T("Lo gestiona el sistema. Se puede reducir con swapoff/fallocate.")
        cands = [(T("Memoria de intercambio"), "/swapfile", swap_tip),
                 (T("Memoria de intercambio"), "/swap.img", swap_tip),
                 (T("Imagen de reposo"), "/private/var/vm/sleepimage",
                  T("La gestiona macOS. Se puede desactivar con: sudo pmset -a hibernatemode 0"))]
        for label, p, tip in cands:
            try:
                items.append((label, p, os.stat(p).st_size, tip))
            except OSError:
                pass
        return items
    """Archivos grandes del sistema que no se pueden borrar a mano, con consejo."""
    items = []
    tips = {
        "hiberfil.sys": (T("Hibernación"),
                         T("Si no usas la hibernación, ejecuta como administrador: powercfg /h off")),
        "pagefile.sys": (T("Memoria virtual"), T("Lo gestiona Windows. Se puede reducir en "
                                                 "Sistema > Configuración avanzada > Rendimiento.")),
        "swapfile.sys": (T("Memoria de apps"), T("Lo gestiona Windows. No se debe borrar.")),
    }
    for fname, (label, tip) in tips.items():
        p = os.path.join(SYSDRIVE, fname)
        try:
            size = os.stat(p).st_size
        except OSError:
            continue
        items.append((label, p, size, tip))
    return items


# --------------------------------------------------------------------------
# Protección de rutas
# --------------------------------------------------------------------------
BLOCK, WARN, OK = "block", "warn", "ok"


def _protected_exact() -> list[str]:
    roots = [HOME, LOCAL, ROAMING, os.path.join(HOME, "AppData"), os.path.dirname(HOME),
             PROGRAMDATA, *PROGRAM_FILES]
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "OneDrive"):
        roots.append(os.path.join(HOME, sub))
    return [norm(r) for r in roots if r]


def protection_level(path: str) -> tuple[str, str]:
    """Indica si una ruta se puede borrar desde el analizador.

    BLOCK: nunca (Windows, raíz de disco, carpetas base de usuario...).
    WARN: posible, pero con aviso (Program Files: mejor desinstalar).
    OK: se puede enviar a la Papelera.
    """
    if not IS_WIN:
        return _posix_protection(path)
    p = norm(path)
    drive, rest = os.path.splitdrive(p)
    if rest in ("", os.sep):
        return BLOCK, T("Es la raíz de un disco.")
    if p in _protected_exact():
        return BLOCK, T("Es una carpeta base del sistema o de tu usuario "
                        "(puedes borrar su contenido, no la carpeta).")
    name =os.path.basename(p).lower()
    if name in {"pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr", "dumpstack.log.tmp"}:
        return BLOCK, T("Archivo del sistema gestionado por Windows.")
    allowed_in_windows = [os.path.join(WINDIR, "Temp"),
                          os.path.join(WINDIR, "SoftwareDistribution", "Download"),
                          os.path.join(WINDIR, "Minidump"),
                          os.path.join(WINDIR, "MEMORY.DMP")]
    if is_inside(p, WINDIR):
        if any(is_inside(p, a) and norm(p) != norm(a) for a in allowed_in_windows[:3]) or norm(p) == norm(allowed_in_windows[3]):
            return OK, ""
        return BLOCK, T("Está dentro de la carpeta de Windows.")
    for sysdir in ("System Volume Information", "$Recycle.Bin", "Recovery", "Boot", "EFI",
                   "$WinREAgent", "$Windows.~BT", "$Windows.~WS", "Config.Msi"):
        if is_inside(p, os.path.join(drive + os.sep, sysdir)):
            return BLOCK, T("Carpeta protegida del sistema.")
    if is_inside(p, os.path.join(PROGRAMDATA, "Microsoft")):
        return BLOCK, T("Datos internos de Windows.")
    for pf in PROGRAM_FILES:
        if is_inside(p, pf):
            return WARN, T("Está en Archivos de programa. Si la app sigue instalada, desinstálala desde la "
                           "pestaña Aplicaciones en lugar de borrar la carpeta.")
    return OK, ""


def _posix_protection(path: str) -> tuple[str, str]:
    p = norm(os.path.realpath(path)) if not os.path.islink(path) else norm(path)
    if p in ("/", ""):
        return BLOCK, T("Es la raíz del disco.")
    if p in [norm(x) for x in _posix_mounts()]:
        return BLOCK, T("Es la raíz de un disco.")
    base = [HOME, os.path.dirname(HOME), MAC_LIB, XDG_CACHE, XDG_CONFIG, XDG_DATA, os.path.join(HOME, ".local"),
            "/Applications", "/Users", "/home", "/Volumes", "/tmp", "/var/tmp", "/private", "/private/tmp", "/opt",
            "/media", "/mnt", "/srv"]
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "Movies", "Public",
                "Escritorio", "Documentos", "Descargas", "Imágenes", "Música", "Vídeos"):
        base.append(os.path.join(HOME, sub))
    if p in [norm(b) for b in base]:
        return BLOCK, T("Es una carpeta base del sistema o de tu usuario "
                        "(puedes borrar su contenido, no la carpeta).")
    for sysdir in ("/System", "/usr", "/bin", "/sbin", "/etc", "/lib", "/lib32", "/lib64", "/libx32", "/boot",
                   "/dev", "/proc", "/sys", "/run", "/snap", "/var/lib", "/var/db", "/Library", "/private/etc",
                   "/private/var/db", "/cores", os.path.join(MAC_LIB, "Keychains"), os.path.join(HOME, ".ssh"),
                   os.path.join(HOME, ".gnupg")):
        if is_inside(p, sysdir):
            return BLOCK, T("Carpeta protegida del sistema.")
    if is_inside(p, "/Applications") or is_inside(p, "/opt"):
        return WARN, T("Es una aplicación instalada. Mejor desinstálala desde la sección Aplicaciones.")
    return OK, ""


# --------------------------------------------------------------------------
# Borrado
# --------------------------------------------------------------------------
@dataclass
class DeleteResult:
    freed: int = 0
    deleted: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, o: "DeleteResult") -> None:
        self.freed += o.freed
        self.deleted += o.deleted
        self.failed += o.failed
        self.errors.extend(o.errors[:20])


def _clear_readonly(path: str) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _delete_permanent(path: str) -> DeleteResult:
    r = DeleteResult()
    if os.path.islink(path) or (os.path.isfile(path)):
        try:
            size = os.lstat(path).st_size
            try:
                os.remove(path)
            except PermissionError:
                _clear_readonly(path)
                os.remove(path)
            r.freed += size
            r.deleted += 1
        except OSError as e:
            r.failed += 1
            r.errors.append(f"{path}: {e.strerror or e}")
        return r
    # carpeta: borrar de abajo arriba saltando lo bloqueado, sin seguir enlaces
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for f in files:
            fp = os.path.join(root, f)
            try:
                size = os.lstat(fp).st_size
                try:
                    os.remove(fp)
                except PermissionError:
                    _clear_readonly(fp)
                    os.remove(fp)
                r.freed += size
                r.deleted += 1
            except OSError as e:
                r.failed += 1
                if len(r.errors) < 20:
                    r.errors.append(f"{fp}: {e.strerror or e}")
        for d in dirs:
            dp = os.path.join(root, d)
            try:
                if os.path.islink(dp) or (hasattr(os.path, "isjunction") and os.path.isjunction(dp)):
                    os.unlink(dp) if os.path.islink(dp) else os.rmdir(dp)
                else:
                    os.rmdir(dp)
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass
    return r


def _user_trash_path(path: str) -> str | None:
    """Destino libre en ~/.Trash del usuario real para `path` (macOS), o None si no está en su mismo disco."""
    trash = os.path.join(HOME, ".Trash")
    try:
        if os.lstat(path).st_dev != os.stat(HOME).st_dev:
            return None
    except OSError:
        return None
    name = os.path.basename(path.rstrip("/"))
    dest = os.path.join(trash, name)
    if os.path.lexists(dest):
        stem, ext = os.path.splitext(name)
        dest = os.path.join(trash, f"{stem} {time.strftime('%H.%M.%S')}{ext}")
        i = 2
        while os.path.lexists(dest):
            dest = os.path.join(trash, f"{stem} {time.strftime('%H.%M.%S')} {i}{ext}")
            i += 1
    return dest


def _move_to_user_trash(path: str) -> bool:
    """macOS como root: send2trash mandaría las cosas a la Papelera de root, que el usuario no ve."""
    dest = _user_trash_path(path)
    if not dest:
        return False
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.rename(path, dest)
        return True
    except OSError:
        return False


def _delete_recycle(path: str) -> DeleteResult:
    from send2trash import send2trash
    r = DeleteResult()
    size, n = dir_size(path)
    try:
        if not (IS_MAC and privs.elevated_for_user() and _move_to_user_trash(path)):
            send2trash(path)
        r.freed += size
        r.deleted += max(n, 1)
    except Exception as e:  # noqa: BLE001
        r.failed += 1
        r.errors.append(f"{path}: {e}")
    return r


def delete_paths(paths: Iterable[str], permanent: bool,
                 progress: Callable[[str], None] | None = None,
                 trusted: bool = False) -> DeleteResult:
    """Borra rutas. Si `trusted` es False se comprueba la protección de cada ruta."""
    total = DeleteResult()
    for p in paths:
        if not os.path.lexists(p):
            continue
        if not trusted and protection_level(p)[0] == BLOCK:
            total.failed += 1
            total.errors.append(T("{path}: ruta protegida, no se ha tocado", path=p))
            continue
        if progress:
            progress(p)
        total.merge(_delete_permanent(p) if permanent else _delete_recycle(p))
    return total


# --------------------------------------------------------------------------
# Papelera de reciclaje (Windows)
# --------------------------------------------------------------------------
def _trash_dirs() -> list[str]:
    if IS_MAC:
        return [os.path.join(HOME, ".Trash")]
    return [os.path.join(XDG_DATA, "Trash", "files")]


def recycle_bin_size() -> tuple[int, int]:
    """(bytes, elementos). En macOS sin «Acceso total al disco» la Papelera no se puede leer: (-1, -1)."""
    if not IS_WIN:
        size = n = 0
        for d in _trash_dirs():
            try:
                n += len(os.listdir(d))
            except PermissionError:
                if IS_MAC:
                    return -1, -1
                continue
            except OSError:
                continue
            size += dir_size(d)[0]
        return size, n
    import ctypes
    from ctypes import wintypes

    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong),
                    ("i64NumItems", ctypes.c_longlong)]

    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
        return info.i64Size, info.i64NumItems
    return 0, 0


def empty_recycle_bin() -> bool:
    if not IS_WIN:
        ok = True
        dirs = _trash_dirs() + ([os.path.join(XDG_DATA, "Trash", "info")] if IS_LINUX else [])
        for d in dirs:
            try:
                entries = [e.path for e in os.scandir(d)]
            except PermissionError:
                if IS_MAC:  # sin «Acceso total al disco»: la vacía Finder (pide permiso la primera vez)
                    return _finder(['tell application "Finder" to empty trash'])[0]
                continue
            except OSError:
                continue
            ok &= delete_paths(entries, True, trusted=True).failed == 0
        return ok
    import ctypes
    res = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x2 | 0x4)
    return res in (0, -2147418113)  # S_OK o E_UNEXPECTED (ya vacía)


def is_admin() -> bool:
    if not IS_WIN:
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    import ctypes
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def can_elevate() -> bool:
    """Si la app sabe reabrirse con permisos de administrador en este sistema."""
    return IS_WIN or IS_MAC


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _admin_shell(cmd: str, prompt: str = "") -> tuple[bool, str]:
    """macOS: ejecuta `cmd` como root con el diálogo nativo de contraseña. Devuelve (ok, salida) si va bien y
    (False, error) si no; el error es 'cancel' si el usuario cancela."""
    if is_admin():
        try:
            p = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            return False, str(e)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, p.stderr.strip())
    script = "do shell script " + _applescript_str(cmd)
    if prompt:
        script += " with prompt " + _applescript_str(prompt)
    script += " with administrator privileges"
    try:
        p = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if p.returncode == 0:
        return True, p.stdout.strip()
    err = p.stderr.strip()
    return False, "cancel" if "-128" in err else err


def _finder(lines: list[str], args: list[str] | None = None) -> tuple[bool, str]:
    """macOS: AppleScript para Finder, siempre como el usuario real (aunque la app sea root).
    Devuelve (ok, error); error 'cancel' (cancelado) o 'automation' (sin permiso para controlar Finder)."""
    cmd = ["osascript"]
    if args is not None:
        lines = ["on run argv"] + lines + ["end run"]
    for ln in lines:
        cmd += ["-e", ln]
    cmd += args or []
    try:
        p = subprocess.run(privs.as_user_cmd(cmd), capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    err = p.stderr.strip()
    if p.returncode == 0:
        return True, ""
    if "-128" in err:
        return False, "cancel"
    if "-1743" in err or "-10004" in err:
        return False, "automation"
    return False, err


ELEVATE_ERROR = ""  # por qué falló el último relaunch_as_admin() ("" si se canceló o fue bien)


def elevate_log() -> str:
    """Registro de la copia con permisos de administrador (macOS)."""
    return os.path.join(MAC_LIB, "Logs", "DesktopFreeSpace", "admin.log")


def signal_ready() -> None:
    """La copia abierta con permisos avisa a la que la lanzó de que ya tiene ventana (ver _mac_relaunch_admin)."""
    path = os.environ.pop("DFS_READY_FILE", "")
    if path:
        try:
            with open(path, "w") as fh:
                fh.write(str(os.getpid()))
            privs.fix_owner(path)
        except OSError:
            pass


def _mac_relaunch_admin() -> bool:
    """Abre la app como root en la sesión gráfica del usuario.

    `do shell script ... with administrator privileges` ejecuta el comando fuera de la sesión gráfica: una app
    lanzada así no puede conectar con el WindowServer y se cierra sin mostrar nada. `launchctl asuser <uid>` la
    lanza dentro de la sesión del usuario (sigue siendo root). Se espera a que la copia nueva avise de que tiene
    ventana; si no lo hace, esta no se cierra y ELEVATE_ERROR explica el porqué (con el final del registro).
    """
    global ELEVATE_ERROR
    import shlex
    import tempfile
    ELEVATE_ERROR = ""
    argv = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(sys.argv[0])]
    uid = os.getuid()
    ready = os.path.join(tempfile.gettempdir(), f"dfs-admin-ready-{os.getpid()}")
    log = elevate_log()
    try:
        os.remove(ready)
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "w", encoding="utf-8") as fh:  # creado por el usuario: root solo añade
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + " relaunch as admin\n")
    except OSError:
        log = "/dev/null"
    envs = {
        "HOME": HOME, "DFS_USER_HOME": HOME, "DFS_USER_UID": str(uid), "DFS_USER_GID": str(os.getgid()),
        "DFS_USER_TMPDIR": tempfile.gettempdir(), "DFS_READY_FILE": ready, "PYINSTALLER_RESET_ENVIRONMENT": "1",
        "PATH": env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin") + ":/opt/homebrew/bin:/usr/local/bin",
        "LANG": env("LANG", "en_US.UTF-8"),
    }
    cmd = (f"cd /; /bin/launchctl asuser {uid} /usr/bin/nohup /usr/bin/env "
           + " ".join(f"{k}={shlex.quote(v)}" for k, v in envs.items()) + " "
           + " ".join(shlex.quote(a) for a in argv) + f" >>{shlex.quote(log)} 2>&1 </dev/null & echo $!")
    ok, out = _admin_shell(cmd, T("Desktop Free Space necesita permisos de administrador para limpiar "
                                  "carpetas del sistema y desinstalar aplicaciones."))
    if not ok:
        ELEVATE_ERROR = "" if out == "cancel" else out
        return False
    try:
        pid = int(out.split()[-1])
    except (ValueError, IndexError):
        pid = 0
    deadline = time.time() + 45  # la primera vez macOS puede tardar en comprobar la app
    while time.time() < deadline:
        if os.path.exists(ready):
            try:
                os.remove(ready)
            except OSError:
                pass
            return True
        if pid:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:  # la copia con permisos se ha cerrado
                break
            except PermissionError:  # existe (es de root)
                pass
        time.sleep(0.25)
    tail = ""
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            tail = "".join(fh.readlines()[-12:]).strip()
    except OSError:
        pass
    ELEVATE_ERROR = T("La copia con permisos de administrador no llegó a abrirse.") + (
        f"\n\n{tail}" if tail else "") + "\n\n" + T("Registro: {path}", path=log)
    return False


def relaunch_as_admin() -> bool:
    """Abre otra copia de la app con permisos de administrador. True si se abrió (hay que cerrar esta)."""
    if IS_MAC:
        return _mac_relaunch_admin()
    if not IS_WIN:
        return False
    import ctypes
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, ""
    else:
        exe, params = sys.executable, f'"{os.path.abspath(sys.argv[0])}"'
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1) > 32


def relaunch_self() -> bool:
    """Abre otra instancia de la app (p. ej. tras cambiar el idioma). True si se pudo lanzar."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # la copia nueva no reutiliza la carpeta temporal de esta
    try:
        if getattr(sys, "frozen", False):
            # Como root se lanza el ejecutable directamente: `open` la abriría como el usuario, sin permisos
            bundle = _mac_bundle() if IS_MAC and not is_admin() else None
            if bundle:
                subprocess.Popen(["open", "-n", bundle], env=env)
            else:
                subprocess.Popen([sys.executable], env=env, close_fds=True)
        else:
            subprocess.Popen([sys.executable, os.path.abspath(sys.argv[0])], env=env, close_fds=True)
        return True
    except OSError:
        return False


def open_in_explorer(path: str) -> None:
    if IS_WIN:
        if os.path.isfile(path):
            subprocess.Popen(["explorer", "/select,", path])
        else:
            os.startfile(path)  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", path])
    else:
        subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])


def launch(target: str) -> None:
    """Abre una herramienta del sistema, una URL de ajustes o un programa."""
    if IS_WIN:
        os.startfile(target)  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.Popen(["open", target])
    else:
        exe = shutil.which(target.split()[0])
        if exe:
            subprocess.Popen(target.split())
        else:
            subprocess.Popen(["xdg-open", target])


def system_tools() -> list[tuple[str, str, str]]:
    """Herramientas nativas del sistema para la página de Resumen: (título, descripción, destino)."""
    if IS_WIN:
        return [(T("Liberador de espacio"), T("Restos de actualizaciones y del sistema"), "cleanmgr.exe"),
                (T("Sensor de almacenamiento"), T("Limpieza automática programada"), "ms-settings:storagesense"),
                (T("Puntos de restauración"), T("Cuánto ocupan las copias del sistema"),
                 "SystemPropertiesProtection.exe")]
    if IS_MAC:
        return [(T("Almacenamiento"), T("Recomendaciones de espacio de macOS"),
                 "x-apple.systempreferences:com.apple.settings.Storage"),
                (T("Monitor de Actividad"), T("Procesos y uso de disco"),
                 "/System/Applications/Utilities/Activity Monitor.app"),
                (T("Utilidad de Discos"), T("Volúmenes, particiones e instantáneas"),
                 "/System/Applications/Utilities/Disk Utility.app")]
    tools = []
    for exe, t1, t2 in (("baobab", T("Analizador de uso de disco"),
                         T("Herramienta de GNOME para ver el uso del disco")),
                        ("gnome-system-monitor", T("Monitor del sistema"), T("Procesos y sistemas de archivos")),
                        ("filelight", "Filelight", T("Analizador de disco de KDE")),
                        ("gnome-disks", T("Discos"), T("Volúmenes y particiones"))):
        if shutil.which(exe):
            tools.append((t1, t2, exe))
    return tools[:3]


# --------------------------------------------------------------------------
# Categorías de limpieza
# --------------------------------------------------------------------------
SAFE, REVIEW = "Seguro", "Revisar"


@dataclass
class Category:
    id: str
    group: str
    name: str
    description: str
    patterns: list[str]           # rutas o globs; se borra su CONTENIDO (o el archivo)
    risk: str = SAFE
    admin: bool = False
    close_apps: str = ""
    exclude: set[str] = field(default_factory=set)   # nombres a excluir de los globs
    min_age_days: int = 0                             # solo elementos sin tocar desde hace N días
    targets: list[str] = field(default_factory=list)
    target_sizes: dict[str, int] = field(default_factory=dict)
    size: int = 0
    files: int = 0

    def resolve(self) -> list[str]:
        out: list[str] = []
        seen = set()
        for pat in self.patterns:
            pat = os.path.expandvars(os.path.expanduser(pat))
            matches = glob.glob(pat) if any(c in pat for c in "*?[") else [pat]
            for m in matches:
                if self.exclude and os.path.basename(m).lower() in self.exclude:
                    continue
                if os.path.lexists(m) and norm(m) not in seen:
                    seen.add(norm(m))
                    out.append(m)
        return out

    def items(self) -> list[str]:
        """Elementos concretos que se borrarían (contenido de cada carpeta objetivo)."""
        items = []
        for t in self.targets:
            if os.path.isdir(t) and not os.path.islink(t):
                try:
                    items.extend(e.path for e in os.scandir(t))
                except OSError:
                    pass
            else:
                items.append(t)
        if self.min_age_days:
            import time
            limit = time.time() - self.min_age_days * 86400
            fresh = []
            for it in items:
                try:
                    if os.lstat(it).st_mtime < limit:
                        fresh.append(it)
                except OSError:
                    pass
            items = fresh
        return items


def _hf_home() -> str:
    return env("HF_HOME", os.path.join(HOME, ".cache", "huggingface"))


def _ollama_models() -> str:
    return env("OLLAMA_MODELS", os.path.join(HOME, ".ollama", "models"))


CHROMIUM_CACHE_DIRS = ["Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
                       "DawnWebGPUCache", "GrShaderCache", "ShaderCache"]


def _chromium(base: str) -> list[str]:
    pats = []
    for prof in (r"Default", r"Profile *", r"Guest Profile"):
        for c in CHROMIUM_CACHE_DIRS:
            pats.append(os.path.join(base, prof, c))
    for c in ("GrShaderCache", "ShaderCache", "component_crx_cache"):
        pats.append(os.path.join(base, c))
    return pats


def _electron_apps() -> list[str]:
    pats = []
    for base in (ROAMING, LOCAL):
        for c in ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
                  "DawnWebGPUCache", "CachedData", "CachedExtensionVSIXs", "Crashpad\\completed"):
            pats.append(os.path.join(base, "*", c))
    return pats


def build_categories() -> list[Category]:
    return _windows_categories() if IS_WIN else _posix_categories()


def _windows_categories() -> list[Category]:
    L, R, H, W = LOCAL, ROAMING, HOME, WINDIR
    cats = [
        # --- Sistema ---
        Category("tmp_user", T("Sistema"), T("Temporales de usuario"),
                 T("Archivos temporales que dejan los programas (%TEMP%). Lo que esté en uso se salta."),
                 [TEMP]),
        Category("tmp_win", T("Sistema"), T("Temporales de Windows"),
                 T(r"C:\Windows\Temp. Necesita permisos de administrador."), [os.path.join(W, "Temp")], admin=True),
        Category("wu", T("Sistema"), T("Descargas de Windows Update"),
                 T("Instaladores de actualizaciones ya aplicadas. Windows los vuelve a descargar si hacen falta."),
                 [os.path.join(W, "SoftwareDistribution", "Download")], admin=True),
        Category("do", T("Sistema"), T("Caché de Optimización de distribución"),
                 T("Copias de actualizaciones compartidas con otros PCs."),
                 [os.path.join(W, r"ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache")],
                 admin=True),
        Category("dumps", T("Sistema"), T("Volcados de errores e informes"),
                 T("Volcados de memoria tras cuelgues e informes de errores de Windows (WER)."),
                 [os.path.join(L, "CrashDumps"), os.path.join(W, "Minidump"), os.path.join(W, "MEMORY.DMP"),
                  os.path.join(L, r"Microsoft\Windows\WER\ReportArchive"),
                  os.path.join(L, r"Microsoft\Windows\WER\ReportQueue"),
                  os.path.join(PROGRAMDATA, r"Microsoft\Windows\WER\ReportArchive"),
                  os.path.join(PROGRAMDATA, r"Microsoft\Windows\WER\ReportQueue")]),
        Category("thumbs", T("Sistema"), T("Caché de miniaturas"),
                 T("Miniaturas de imágenes del Explorador. Se regeneran solas."),
                 [os.path.join(L, r"Microsoft\Windows\Explorer\thumbcache_*.db"),
                  os.path.join(L, r"Microsoft\Windows\Explorer\iconcache_*.db")]),
        Category("gpu", T("Sistema"), T("Cachés de sombreadores de la GPU"),
                 T("Cachés de DirectX y NVIDIA/AMD. "
                   "Se regeneran (los juegos pueden tardar algo más la primera vez)."),
                 [os.path.join(L, "D3DSCache"), os.path.join(L, r"NVIDIA\DXCache"), os.path.join(L, r"NVIDIA\GLCache"),
                  os.path.join(L, r"NVIDIA Corporation\NV_Cache"), os.path.join(L, r"AMD\DxCache"),
                  os.path.join(L, r"AMD\DxcCache"), os.path.join(L, r"AMD\VkCache")]),
        # --- Navegadores ---
        Category("chrome", T("Navegadores"), T("Caché de Google Chrome"),
                 T("No borra contraseñas, historial ni sesiones."),
                 _chromium(os.path.join(L, r"Google\Chrome\User Data")), close_apps="Chrome"),
        Category("edge", T("Navegadores"), T("Caché de Microsoft Edge"),
                 T("No borra contraseñas, historial ni sesiones."),
                 _chromium(os.path.join(L, r"Microsoft\Edge\User Data")), close_apps="Edge"),
        Category("brave", T("Navegadores"), T("Caché de Brave"), T("No borra contraseñas, historial ni sesiones."),
                 _chromium(os.path.join(L, r"BraveSoftware\Brave-Browser\User Data")), close_apps="Brave"),
        Category("opera", T("Navegadores"), T("Caché de Opera"), T("No borra contraseñas, historial ni sesiones."),
                 [os.path.join(L, r"Opera Software\*\Cache"), os.path.join(R, r"Opera Software\*\Code Cache")],
                 close_apps="Opera"),
        Category("firefox", T("Navegadores"), T("Caché de Firefox"),
                 T("No borra contraseñas, historial ni sesiones."),
                 [os.path.join(L, r"Mozilla\Firefox\Profiles\*\cache2")], close_apps="Firefox"),
        Category("electron", T("Navegadores"), T("Cachés de apps de escritorio"),
                 T("Cachés de apps tipo VS Code, Discord, Slack, Teams, Spotify, Cursor... Se regeneran solas."),
                 _electron_apps(), close_apps=T("esas aplicaciones")),
        # --- Desarrollo ---
        Category("pip", T("Desarrollo"), T("Caché de pip (Python)"),
                 T("Paquetes descargados. pip los vuelve a bajar si hacen falta."),
                 [os.path.join(L, r"pip\Cache"), os.path.join(L, r"pip\cache"), os.path.join(H, r".cache\pip")]),
        Category("uv", T("Desarrollo"), T("Caché de uv (Python)"), T("Paquetes descargados por uv."),
                 [os.path.join(L, r"uv\cache"), os.path.join(H, r".cache\uv")]),
        Category("conda", T("Desarrollo"), T("Paquetes descargados de Conda"),
                 T("Equivale a 'conda clean --all'. Revisa si usas entornos sin conexión."),
                 [os.path.join(H, r".conda\pkgs"), os.path.join(H, r"anaconda3\pkgs"),
                  os.path.join(H, r"miniconda3\pkgs"), os.path.join(PROGRAMDATA, r"anaconda3\pkgs"),
                  os.path.join(PROGRAMDATA, r"miniconda3\pkgs")], risk=REVIEW),
        Category("npm", T("Desarrollo"), T("Caché de npm / yarn / pnpm / bun"), T("Paquetes de Node descargados."),
                 [os.path.join(L, "npm-cache"), os.path.join(R, "npm-cache"), os.path.join(L, r"Yarn\Cache"),
                  os.path.join(L, r"pnpm-cache"), os.path.join(H, r".bun\install\cache")]),
        Category("pnpm_store", T("Desarrollo"), T("Almacén de pnpm"),
                 T("Paquetes compartidos por tus proyectos pnpm. Tendrás que hacer 'pnpm install' de nuevo."),
                 [os.path.join(L, r"pnpm\store")], risk=REVIEW),
        Category("gradle", T("Desarrollo"), T("Caché de Gradle"), T("Dependencias y builds de Gradle/Android."),
                 [os.path.join(H, r".gradle\caches"), os.path.join(H, r".gradle\wrapper\dists"),
                  os.path.join(H, r".gradle\daemon")]),
        Category("android", T("Desarrollo"), T("Emuladores e imágenes de Android"),
                 T("Emuladores (AVD) e imágenes de sistema del SDK. Ocupan mucho; bórralos si no los usas."),
                 [os.path.join(H, r".android\avd"), os.path.join(L, r"Android\Sdk\system-images")], risk=REVIEW),
        Category("maven", T("Desarrollo"), T("Repositorio local de Maven"), T("Dependencias Java descargadas."),
                 [os.path.join(H, r".m2\repository")], risk=REVIEW),
        Category("nuget", T("Desarrollo"), T("Cachés de NuGet (.NET)"), T("Paquetes .NET descargados."),
                 [os.path.join(L, r"NuGet\v3-cache"), os.path.join(L, r"NuGet\plugins-cache"),
                  os.path.join(H, r".nuget\packages")], risk=REVIEW),
        Category("cargo", T("Desarrollo"), T("Caché de Cargo (Rust)"), T("Crates descargados."),
                 [os.path.join(H, r".cargo\registry\cache"), os.path.join(H, r".cargo\registry\src"),
                  os.path.join(H, r".cargo\git\checkouts")]),
        Category("go", T("Desarrollo"), T("Caché de Go"), T("Caché de compilación y módulos de Go."),
                 [os.path.join(L, "go-build"), os.path.join(H, r"go\pkg\mod\cache")]),
        Category("platformio", T("Desarrollo"), T("Caché de PlatformIO"), T("Descargas temporales de PlatformIO."),
                 [os.path.join(H, r".platformio\.cache")]),
        Category("electron_dl", T("Desarrollo"), T("Cachés de Electron / Playwright / Cypress"),
                 T("Binarios descargados por herramientas de desarrollo."),
                 [os.path.join(L, r"electron\Cache"), os.path.join(L, r"electron-builder\Cache"),
                  os.path.join(L, r"Cypress\Cache"), os.path.join(L, "ms-playwright")], risk=REVIEW),
        Category("unity", T("Desarrollo"), T("Caché de Unity"), T("Caché de assets y paquetes de Unity."),
                 [os.path.join(L, r"Unity\cache"), os.path.join(R, r"Unity\Asset Store-5.x")], risk=REVIEW),
        Category("vs", T("Desarrollo"), T("Caché de instaladores de Visual Studio"),
                 T("Paquetes de instalación de Visual Studio."),
                 [os.path.join(PROGRAMDATA, r"Microsoft\VisualStudio\Packages")], risk=REVIEW, admin=True),
        # --- IA / Modelos ---
        Category("hf", T("IA / Modelos"), T("Modelos de Hugging Face"),
                 T("Modelos y datasets descargados (transformers, diffusers...). Se vuelven a descargar al usarlos."),
                 [os.path.join(_hf_home(), "hub"), os.path.join(_hf_home(), "datasets"),
                  os.path.join(_hf_home(), "xet")], risk=REVIEW),
        Category("ollama", T("IA / Modelos"), T("Modelos de Ollama"),
                 T("TODOS los modelos de Ollama. Para borrar solo algunos usa la pestaña 'Modelos IA'."),
                 [_ollama_models()], risk=REVIEW),
        Category("lmstudio", T("IA / Modelos"), T("Modelos de LM Studio"),
                 T("Modelos GGUF/MLX descargados en LM Studio."),
                 [os.path.join(H, r".lmstudio\models"), os.path.join(H, r".cache\lm-studio\models")], risk=REVIEW),
        Category("torch", T("IA / Modelos"), T("Caché de PyTorch / Whisper"),
                 T("Pesos descargados por torch.hub, Whisper, etc."),
                 [os.path.join(H, r".cache\torch"), os.path.join(H, r".cache\whisper")], risk=REVIEW),
        Category("ml_misc", T("IA / Modelos"), T("Otros modelos (Keras, DeepFace, rembg, ModelScope...)"),
                 T("Pesos descargados por librerías de IA. Se vuelven a descargar al usarlas."),
                 [os.path.join(H, r".keras\models"), os.path.join(H, r".deepface\weights"),
                  os.path.join(H, ".rembg"), os.path.join(H, ".u2net"), os.path.join(H, ".modelscope"),
                  os.path.join(H, r".cache\modelscope"), os.path.join(H, ".pkuseg"),
                  os.path.join(H, r".cache\insightface"), os.path.join(H, ".insightface"),
                  os.path.join(H, r".cache\clip"), os.path.join(H, r".cache\paddle"),
                  os.path.join(H, r".EasyOCR\model")], risk=REVIEW),
        Category("gpt4all", T("IA / Modelos"), T("Modelos de GPT4All / Jan"),
                 T("Modelos descargados por GPT4All o Jan."),
                 [os.path.join(L, r"nomic.ai\GPT4All"), os.path.join(H, r"jan\models"),
                  os.path.join(R, r"Jan\data\models")], risk=REVIEW),
    ]
    return cats


def _posix_categories() -> list[Category]:
    H, C, L, CFG, DATA = HOME, XDG_CACHE, MAC_LIB, XDG_CONFIG, XDG_DATA
    mc = os.path.join(L, "Caches")          # ~/Library/Caches (macOS)
    sup = os.path.join(L, "Application Support")
    user_cache = mc if IS_MAC else C

    def uc(*names):  # caché de usuario según el sistema
        return [os.path.join(user_cache, n) for n in names]

    # Subcarpetas de la caché de usuario que ya cubren otras categorías (para no contarlas dos veces)
    handled = {"pip", "uv", "yarn", "pnpm", "go-build", "ms-playwright", "cypress", "electron", "electron-builder",
               "huggingface", "torch", "whisper", "lm-studio", "modelscope", "insightface", "clip", "paddle",
               "jetbrains", "homebrew", "com.apple.dt.xcode", "bun", "node-gyp", "deno", "thumbnails",
               "conda", "pypoetry", "typescript", "mesa_shader_cache", "nvidia", "fontconfig"}
    cats = [
        Category("tmp_user", T("Sistema"), T("Temporales antiguos"),
                 T("Archivos temporales de más de 2 días en {path}. Los recientes no se tocan.", path=TEMP),
                 [os.path.join(TEMP, "*")], min_age_days=2),
        Category("app_cache", T("Navegadores"), T("Cachés de apps y navegadores"),
                 (T("Cachés de ~/Library/Caches (Safari, Chrome, Spotify, Slack...). Se regeneran solas.")
                  if IS_MAC else T("Cachés de ~/.cache (Chrome, Firefox, Spotify, Slack...). Se regeneran solas.")),
                 [os.path.join(user_cache, "*")], exclude=handled, close_apps=T("los navegadores y apps abiertas")),
        Category("electron", T("Navegadores"), T("Cachés de apps de escritorio"),
                 T("Cachés de apps tipo VS Code, Discord, Slack, Teams, Cursor... Se regeneran solas."),
                 [os.path.join(sup if IS_MAC else CFG, "*", c) for c in
                  ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
                   "CachedData", "CachedExtensionVSIXs", "Service Worker/CacheStorage")]
                 + [os.path.join(sup if IS_MAC else CFG, d, "Default", c)
                    for d in ("Google/Chrome", "google-chrome", "chromium", "BraveSoftware/Brave-Browser",
                              "Microsoft Edge", "microsoft-edge")
                    for c in ("Code Cache", "GPUCache", "Service Worker/CacheStorage")],
                 close_apps=T("esas aplicaciones")),
        Category("logs", T("Sistema"), T("Registros de usuario"),
                 T("Logs de aplicaciones (~/Library/Logs).") if IS_MAC else
                 T("Registros de aplicaciones y volcados de errores."),
                 [os.path.join(L, "Logs", "*")] if IS_MAC else
                 [os.path.join(DATA, "xorg", "*.log*"), os.path.join(H, ".xsession-errors.old"),
                  "/var/crash/*", os.path.join(DATA, "recently-used.xbel.bak")], min_age_days=1),
        Category("thumbs", T("Sistema"), T("Caché de miniaturas"), T("Miniaturas de imágenes. Se regeneran solas."),
                 [os.path.join(C, "thumbnails"), os.path.join(H, ".thumbnails")] if IS_LINUX else
                 [os.path.join(L, "Caches", "com.apple.QuickLook.thumbnailcache")]),
        Category("gpu", T("Sistema"), T("Cachés de sombreadores de la GPU"),
                 T("Se regeneran (los juegos pueden tardar algo más)."),
                 [os.path.join(C, "mesa_shader_cache"), os.path.join(C, "nvidia"), os.path.join(H, ".nv", "GLCache"),
                  os.path.join(C, "radv_builtin_shaders64")]),
        # --- Desarrollo ---
        Category("pip", T("Desarrollo"), T("Caché de pip / Poetry (Python)"),
                 T("Paquetes descargados. Se vuelven a bajar si hacen falta."),
                 uc("pip", "pypoetry") + [os.path.join(C, "pip")]),
        Category("uv", T("Desarrollo"), T("Caché de uv (Python)"), T("Paquetes descargados por uv."),
                 [os.path.join(C, "uv")] + uc("uv")),
        Category("conda", T("Desarrollo"), T("Paquetes descargados de Conda"),
                 T("Equivale a 'conda clean --all'. Revisa si usas entornos sin conexión."),
                 [os.path.join(H, d, "pkgs") for d in (".conda", "anaconda3", "miniconda3", "miniforge3", "mambaforge")]
                 + ["/opt/anaconda3/pkgs", "/opt/miniconda3/pkgs", "/opt/homebrew/Caskroom/miniconda/base/pkgs"],
                 risk=REVIEW),
        Category("npm", T("Desarrollo"), T("Caché de npm / yarn / pnpm / bun / deno"),
                 T("Paquetes de Node descargados."),
                 [os.path.join(H, ".npm", "_cacache"), os.path.join(H, ".npm", "_npx"), os.path.join(H, ".bun", "install", "cache"),
                  os.path.join(H, ".yarn", "berry", "cache")] + uc("yarn", "Yarn", "node-gyp", "deno", "typescript", "bun")),
        Category("pnpm_store", T("Desarrollo"), T("Almacén de pnpm"),
                 T("Paquetes compartidos por tus proyectos pnpm. Tendrás que hacer 'pnpm install' de nuevo."),
                 [os.path.join(DATA, "pnpm", "store"), os.path.join(L, "pnpm", "store")] + uc("pnpm"), risk=REVIEW),
        Category("gradle", T("Desarrollo"), T("Caché de Gradle"), T("Dependencias y builds de Gradle/Android."),
                 [os.path.join(H, ".gradle", d) for d in ("caches", "wrapper/dists", "daemon")]),
        Category("android", T("Desarrollo"), T("Emuladores e imágenes de Android"),
                 T("Emuladores (AVD) e imágenes de sistema del SDK. Ocupan mucho; bórralos si no los usas."),
                 [os.path.join(H, ".android", "avd"), os.path.join(H, "Android", "Sdk", "system-images"),
                  os.path.join(L, "Android", "sdk", "system-images")], risk=REVIEW),
        Category("xcode", T("Desarrollo"), T("Xcode: DerivedData y simuladores"),
                 T("Compilaciones intermedias, cachés de simuladores y soporte de dispositivos antiguos."),
                 [os.path.join(L, "Developer", "Xcode", "DerivedData"), os.path.join(L, "Developer", "Xcode", "iOS DeviceSupport"),
                  os.path.join(L, "Developer", "Xcode", "watchOS DeviceSupport"),
                  os.path.join(L, "Developer", "CoreSimulator", "Caches"), os.path.join(mc, "com.apple.dt.Xcode")]),
        Category("xcode_arch", T("Desarrollo"), T("Xcode: archivos de apps (Archives)"),
                 T("Builds archivados para publicar en la App Store."),
                 [os.path.join(L, "Developer", "Xcode", "Archives")], risk=REVIEW),
        Category("brew", T("Desarrollo"), T("Caché de Homebrew"),
                 T("Descargas de Homebrew. Equivale a 'brew cleanup'."),
                 uc("Homebrew")),
        Category("maven", T("Desarrollo"), T("Repositorio local de Maven"), T("Dependencias Java descargadas."),
                 [os.path.join(H, ".m2", "repository")], risk=REVIEW),
        Category("nuget", T("Desarrollo"), T("Cachés de NuGet (.NET)"), T("Paquetes .NET descargados."),
                 [os.path.join(H, ".nuget", "packages"), os.path.join(DATA, "NuGet", "v3-cache")], risk=REVIEW),
        Category("cargo", T("Desarrollo"), T("Caché de Cargo (Rust)"), T("Crates descargados."),
                 [os.path.join(H, ".cargo", "registry", "cache"), os.path.join(H, ".cargo", "registry", "src"),
                  os.path.join(H, ".cargo", "git", "checkouts")]),
        Category("go", T("Desarrollo"), T("Caché de Go"), T("Caché de compilación y módulos de Go."),
                 uc("go-build") + [os.path.join(H, "go", "pkg", "mod", "cache")]),
        Category("platformio", T("Desarrollo"), T("Caché de PlatformIO"), T("Descargas temporales de PlatformIO."),
                 [os.path.join(H, ".platformio", ".cache")]),
        Category("electron_dl", T("Desarrollo"), T("Cachés de Electron / Playwright / Cypress"),
                 T("Binarios descargados por herramientas de desarrollo."),
                 uc("electron", "electron-builder", "Cypress", "ms-playwright") + [os.path.join(C, "Cypress")], risk=REVIEW),
        Category("jetbrains", T("Desarrollo"), T("Cachés de JetBrains"),
                 T("Índices y cachés de IntelliJ, PyCharm, WebStorm..."),
                 uc("JetBrains")),
        Category("unity", T("Desarrollo"), T("Caché de Unity"), T("Caché de assets y paquetes de Unity."),
                 uc("unity3d") + [os.path.join(C, "unity3d"), os.path.join(L, "Unity", "cache")], risk=REVIEW),
        # --- IA / Modelos ---
        Category("hf", T("IA / Modelos"), T("Modelos de Hugging Face"),
                 T("Modelos y datasets descargados (transformers, diffusers...). Se vuelven a descargar al usarlos."),
                 [os.path.join(_hf_home(), "hub"), os.path.join(_hf_home(), "datasets"),
                  os.path.join(_hf_home(), "xet")], risk=REVIEW),
        Category("ollama", T("IA / Modelos"), T("Modelos de Ollama"),
                 T("TODOS los modelos de Ollama. Para borrar solo algunos usa la sección «Modelos IA»."),
                 [_ollama_models()], risk=REVIEW),
        Category("lmstudio", T("IA / Modelos"), T("Modelos de LM Studio"),
                 T("Modelos GGUF/MLX descargados en LM Studio."),
                 [os.path.join(H, ".lmstudio", "models"), os.path.join(C, "lm-studio", "models")], risk=REVIEW),
        Category("torch", T("IA / Modelos"), T("Caché de PyTorch / Whisper"),
                 T("Pesos descargados por torch.hub, Whisper, etc."),
                 [os.path.join(C, "torch"), os.path.join(C, "whisper")], risk=REVIEW),
        Category("ml_misc", T("IA / Modelos"), T("Otros modelos (Keras, DeepFace, rembg, ModelScope...)"),
                 T("Pesos descargados por librerías de IA. Se vuelven a descargar al usarlas."),
                 [os.path.join(H, ".keras", "models"), os.path.join(H, ".deepface", "weights"), os.path.join(H, ".rembg"),
                  os.path.join(H, ".u2net"), os.path.join(H, ".modelscope"), os.path.join(C, "modelscope"),
                  os.path.join(H, ".pkuseg"), os.path.join(C, "insightface"), os.path.join(H, ".insightface"),
                  os.path.join(C, "clip"), os.path.join(C, "paddle"), os.path.join(H, ".EasyOCR", "model")], risk=REVIEW),
        Category("gpt4all", T("IA / Modelos"), T("Modelos de GPT4All / Jan"),
                 T("Modelos descargados por GPT4All o Jan."),
                 [os.path.join(DATA, "nomic.ai", "GPT4All"), os.path.join(sup, "nomic.ai", "GPT4All"),
                  os.path.join(H, "jan", "models"), os.path.join(sup, "Jan", "data", "models")], risk=REVIEW),
    ]
    if IS_MAC:
        cats = [c for c in cats if c.id not in ("gpu",)]
        cats.insert(2, Category("sys_cache", T("Sistema"), T("Cachés del sistema"),
                                T("Cachés compartidas de /Library/Caches. Se regeneran solas. "
                                  "Necesita permisos de administrador."),
                                ["/Library/Caches/*"], admin=True))
        cats.insert(5, Category("sys_logs", T("Sistema"), T("Registros del sistema"),
                                T("Logs antiguos de /Library/Logs y /private/var/log. "
                                  "Necesita permisos de administrador."),
                                ["/Library/Logs/*", "/private/var/log/*.gz", "/private/var/log/*.bz2"],
                                min_age_days=7, admin=True))
    else:
        cats = [c for c in cats if c.id not in ("xcode", "xcode_arch")]
        cats.insert(2, Category("pkg_cache", T("Sistema"), T("Caché de paquetes del sistema"),
                                T("Paquetes .deb/.rpm ya instalados (apt/dnf/pacman). "
                                  "Necesita permisos de administrador."),
                                ["/var/cache/apt/archives/*.deb", "/var/cache/pacman/pkg/*", "/var/cache/dnf/*"],
                                admin=True))
    return cats


def scan_category(cat: Category, cancel: threading.Event | None = None) -> Category:
    cat.targets = cat.resolve()
    cat.size = cat.files = 0
    cat.target_sizes = {}
    if cat.min_age_days:
        for it in cat.items():
            s, n = dir_size(it, cancel)
            cat.size += s
            cat.files += n
        cat.target_sizes = {t: 0 for t in cat.targets}
        return cat
    for t in cat.targets:
        s, n = dir_size(t, cancel)
        cat.target_sizes[t] = s
        cat.size += s
        cat.files += n
    return cat


def clean_category(cat: Category, permanent: bool,
                   progress: Callable[[str], None] | None = None) -> DeleteResult:
    # Las rutas de las categorías son fijas y conocidas: se borra su contenido.
    return delete_paths(cat.items(), permanent, progress, trusted=True)


# --------------------------------------------------------------------------
# Analizador de carpetas (un solo recorrido: árbol + archivos grandes + modelos)
# --------------------------------------------------------------------------
class Node:
    __slots__ = ("name", "path", "size", "files", "children", "own_files", "top_files", "is_file")

    def __init__(self, name: str, path: str, is_file: bool = False):
        self.name = name
        self.path = path
        self.size = 0
        self.files = 0
        self.own_files = 0  # bytes de archivos directamente en esta carpeta
        self.children: list[Node] = []
        self.top_files: list[Node] = []  # archivos grandes de esta carpeta (para dibujarlos en el mapa)
        self.is_file = is_file


TOP_FILE_MIN = 1024 * 1024   # archivos de 1 MB o más se guardan uno a uno en el árbol
TOP_FILES_PER_DIR = 30


@dataclass
class ScanResult:
    root: Node
    big_files: list[tuple[int, str]]
    model_files: list[tuple[int, str]]
    errors: int
    ext_stats: dict[str, list[int]] = field(default_factory=dict)      # ext -> [bytes, files]
    size_buckets: dict[int, list[str]] = field(default_factory=dict)  # tamaño -> rutas (≥ 1 MB)
    mtimes: dict[str, float] = field(default_factory=dict)            # ruta -> fecha (archivos grandes)

    def kinds(self) -> list[tuple[str, int, int]]:
        """Uso por tipo de archivo: [(tipo, bytes, archivos)] de mayor a menor."""
        agg: dict[str, list[int]] = {}
        for ext, (b, n) in self.ext_stats.items():
            k = kind_of(ext)
            a = agg.setdefault(k, [0, 0])
            a[0] += b
            a[1] += n
        return sorted(((k, b, n) for k, (b, n) in agg.items()), key=lambda x: x[1], reverse=True)


KINDS = {
    T("Vídeo"): "mp4 mkv avi mov wmv flv webm m4v mpg mpeg ts m2ts 3gp vob",
    T("Imágenes"): "jpg jpeg png gif bmp tif tiff webp heic heif raw cr2 nef arw dng psd svg ico avif exr hdr",
    T("Audio"): "mp3 wav flac aac ogg m4a wma opus aiff alac mid midi",
    T("Documentos"): "pdf doc docx xls xlsx ppt pptx odt ods odp txt rtf md csv epub mobi pages numbers key",
    T("Comprimidos y discos"): "zip rar 7z tar gz tgz bz2 xz zst iso img dmg vhd vhdx vmdk qcow2 cab wim esd",
    T("Modelos de IA"): "gguf ggml safetensors ckpt pt pth onnx h5 keras tflite pb mlmodel npz",
    T("Programas e instaladores"): "exe msi dll sys app pkg deb rpm appimage apk ipa so dylib jar msix appx snap "
                                   "flatpak",
    T("Código y desarrollo"): "py js ts tsx jsx java c cpp h hpp cs go rs rb php swift kt json xml yml yaml html css "
                           "scss lock map pyc class o obj lib a pdb wasm ipynb",
    T("Bases de datos y caché"): "db sqlite sqlite3 ldb log tmp cache dat idx pack bin",
    T("Juegos y 3D"): "pak vpk unity3d assets fbx obj blend glb gltf uasset umap bsa ba2",
}
_KIND_BY_EXT = {e: k for k, exts in KINDS.items() for e in exts.split()}


def kind_of(ext: str) -> str:
    return _KIND_BY_EXT.get(ext.lower().lstrip("."), T("Otros"))


def _physical_size(entry: os.DirEntry, seen: set[tuple[int, int]]) -> int:
    """Espacio que ocupa de verdad: bloques reservados en macOS/Linux y enlaces duros una sola vez."""
    if IS_WIN:
        return _entry_size(entry)[0]
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if st.st_nlink > 1:
        key = (st.st_dev, st.st_ino)
        if key in seen:
            return 0
        seen.add(key)
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def files_inside(node: Node) -> list[Node]:
    """Archivos grandes guardados uno a uno de una carpeta (ya ordenados de mayor a menor)."""
    return node.top_files


def loose_bytes(node: Node) -> int:
    """Bytes de archivos de la carpeta que no se guardan uno a uno (pequeños)."""
    return max(0, node.own_files - sum(f.size for f in node.top_files))


def local_snapshots() -> list[str]:
    """Instantáneas locales de Time Machine (macOS). Pueden ocupar mucho sin verse en Finder."""
    if not IS_MAC:
        return []
    try:
        out = subprocess.run(["tmutil", "listlocalsnapshots", "/"], capture_output=True, text=True,
                             timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.strip() for ln in out.splitlines() if "com.apple" in ln]


SKIP_ROOT_DIRS = {"/proc", "/sys", "/dev", "/run", "/System/Volumes", "/Volumes", "/private/var/vm", "/snap"}


def scan_tree(root_path: str, cancel: threading.Event | None = None,
              progress: Callable[[int, int, str], None] | None = None,
              top_n: int = 1000) -> ScanResult:
    # El árbol no tiene ciclos (se libera solo), pero crea millones de objetos: con el recolector de Python
    # activo saltan recolecciones completas que congelan todos los hilos cientos de ms (y frenan el análisis).
    gc_was = gc.isenabled()
    gc.disable()
    try:
        return _scan_tree(root_path, cancel, progress, top_n)
    finally:
        if gc_was:
            gc.enable()


def _scan_tree(root_path: str, cancel: threading.Event | None, progress, top_n: int) -> ScanResult:
    root = Node(root_path, root_path)
    big: list[tuple[int, str]] = []  # min-heap
    exts: dict[str, list[int]] = {}
    buckets: dict[int, list[str]] = {}
    skip = {norm(p) for p in SKIP_ROOT_DIRS} if not IS_WIN else set()
    models: list[tuple[int, str]] = []
    errors = 0
    count = 0
    total_bytes = 0
    seen_links: set[tuple[int, int]] = set()  # enlaces duros: solo cuentan una vez
    last_progress = 0.0
    # recorrido iterativo en pre-orden; luego se suman tamaños en post-orden
    order: list[Node] = []
    stack = [root]
    while stack:
        if cancel is not None and cancel.is_set():
            break
        node = stack.pop()
        order.append(node)
        try:
            with os.scandir(node.path) as it:
                entries = list(it)
        except OSError:
            errors += 1
            continue
        tops: list[tuple[int, str, str]] = []
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if _is_link_dir(e) or (skip and norm(e.path) in skip):
                        continue
                    child = Node(e.name, e.path)
                    node.children.append(child)
                    stack.append(child)
                else:
                    s = _physical_size(e, seen_links)
                    if s >= TOP_FILE_MIN:
                        tops.append((s, e.name, e.path))
                    node.own_files += s
                    node.files += 1
                    count += 1
                    total_bytes += s
                    dot = e.name.rfind(".")
                    ext = e.name[dot + 1:].lower() if 0 < dot < len(e.name) - 1 else ""
                    st = exts.get(ext)
                    if st is None:
                        exts[ext] = [s, 1]
                    else:
                        st[0] += s
                        st[1] += 1
                    if s >= 1024 * 1024:
                        buckets.setdefault(s, []).append(e.path)
                    if len(big) < top_n:
                        heapq.heappush(big, (s, e.path))
                    elif s > big[0][0]:
                        heapq.heapreplace(big, (s, e.path))
                    if s >= MODEL_MIN_SIZE and os.path.splitext(e.name)[1].lower() in MODEL_EXTENSIONS:
                        models.append((s, e.path))
                    elif s >= MODEL_MIN_SIZE and "blobs" in e.path.lower() and e.name.startswith("sha256"):
                        models.append((s, e.path))
            except OSError:
                errors += 1
        if tops:
            tops.sort(reverse=True)
            for s, name, path in tops[:TOP_FILES_PER_DIR]:
                f = Node(name, path, True)
                f.size, f.files = s, 1
                node.top_files.append(f)
        if progress and len(order) % 16 == 0:
            now = time.monotonic()
            if now - last_progress >= 0.08:  # ~12 avisos por segundo: el mapa en vivo crece con fluidez
                last_progress = now
                progress(count, total_bytes, node.path)
    for node in reversed(order):
        node.size = node.own_files + sum(c.size for c in node.children)
        node.files += sum(c.files for c in node.children)
        node.children.sort(key=lambda c: c.size, reverse=True)
    big.sort(reverse=True)
    models.sort(reverse=True)
    mtimes = {}
    for _s, p in big:
        try:
            mtimes[p] = os.stat(p).st_mtime
        except OSError:
            pass
    buckets = {k: v for k, v in buckets.items() if len(v) > 1}
    return ScanResult(root, big, models, errors, exts, buckets, mtimes)


# --------------------------------------------------------------------------
# Duplicados (mismo tamaño -> mismo hash parcial -> mismo hash completo)
# --------------------------------------------------------------------------
def _hash(path: str, partial: bool, cancel=None) -> str | None:
    import hashlib
    h = hashlib.blake2b(digest_size=20)
    try:
        with open(path, "rb") as fh:
            if partial:
                h.update(fh.read(65536))
                try:
                    fh.seek(-65536, os.SEEK_END)
                except OSError:
                    pass
                h.update(fh.read(65536))
            else:
                while True:
                    if cancel is not None and cancel.is_set():
                        return None
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


@dataclass
class DupGroup:
    size: int
    paths: list[str]

    @property
    def wasted(self) -> int:
        return self.size * (len(self.paths) - 1)


def find_duplicates(res: "ScanResult", min_size: int = 1024 * 1024, cancel=None,
                    progress: Callable[[str], None] | None = None) -> list[DupGroup]:
    groups: list[DupGroup] = []
    cands = sorted(((s, p) for s, p in res.size_buckets.items() if s >= min_size), reverse=True)
    for size, paths in cands:
        if cancel is not None and cancel.is_set():
            break
        if progress:
            progress(paths[0])
        seen_ino, uniq = set(), []
        for p in paths:  # los enlaces duros no son duplicados reales
            try:
                st = os.stat(p)
                key = (st.st_dev, st.st_ino)
            except OSError:
                continue
            if key[1] and key in seen_ino:
                continue
            seen_ino.add(key)
            uniq.append(p)
        by_part: dict[str, list[str]] = {}
        for p in uniq:
            hp = _hash(p, True)
            if hp:
                by_part.setdefault(hp, []).append(p)
        for same in by_part.values():
            if len(same) < 2:
                continue
            if size <= 131072:
                groups.append(DupGroup(size, same))
                continue
            by_full: dict[str, list[str]] = {}
            for p in same:
                hf = _hash(p, False, cancel)
                if hf:
                    by_full.setdefault(hf, []).append(p)
            groups.extend(DupGroup(size, g) for g in by_full.values() if len(g) > 1)
    groups.sort(key=lambda g: g.wasted, reverse=True)
    return groups


def export_csv(res: "ScanResult", path: str) -> None:
    import csv
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow([T("tipo"), T("ruta"), "bytes", T("tamaño"), T("archivos")])
        stack = [(res.root, 0)]
        while stack:
            n, depth = stack.pop()
            w.writerow([T("carpeta"), n.path, n.size, human(n.size), n.files])
            if depth < 3:
                stack.extend((c, depth + 1) for c in reversed(n.children[:50]))
        for s, p in res.big_files:
            w.writerow([T("archivo"), p, s, human(s), 1])


# --------------------------------------------------------------------------
# Ollama: nombres de modelos a partir de los manifiestos
# --------------------------------------------------------------------------
@dataclass
class OllamaModel:
    name: str
    size: int
    blobs: list[str]
    manifest: str


def list_ollama_models() -> list[OllamaModel]:
    base = _ollama_models()
    mroot = os.path.join(base, "manifests")
    out: list[OllamaModel] = []
    if not os.path.isdir(mroot):
        return out
    for root, _dirs, files in os.walk(mroot):
        for f in files:
            mp = os.path.join(root, f)
            try:
                with open(mp, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                continue
            rel = os.path.relpath(mp, mroot).replace("\\", "/").split("/")
            # registry.ollama.ai/library/llama3/latest -> llama3:latest
            if len(rel) >= 2:
                name = ("/".join(rel[2:-1]) if rel[1] == "library" else "/".join(rel[1:-1])) + ":" + rel[-1]
                if rel[0] != "registry.ollama.ai":
                    name = rel[0] + "/" + name
            else:
                name = f
            blobs, size = [], 0
            for layer in [data.get("config", {})] + data.get("layers", []):
                dg = layer.get("digest", "")
                if dg:
                    bp = os.path.join(base, "blobs", dg.replace(":", "-"))
                    blobs.append(bp)
                    size += layer.get("size", 0)
            out.append(OllamaModel(name, size, blobs, mp))
    out.sort(key=lambda m: m.size, reverse=True)
    return out


def ollama_remove(name: str) -> tuple[bool, str]:
    exe = shutil.which("ollama")
    if not exe:
        return False, T("No se encuentra el comando 'ollama'.")
    flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
    try:
        p = subprocess.run([exe, "rm", name], capture_output=True, text=True, timeout=120, creationflags=flags)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


# --------------------------------------------------------------------------
# Aplicaciones instaladas y posibles residuos
# --------------------------------------------------------------------------
@dataclass
class InstalledApp:
    name: str
    publisher: str
    version: str
    size: int            # bytes (estimado por el instalador o calculado)
    location: str
    uninstall: str
    install_date: str
    source: str


def _run(cmd: list[str], timeout=60) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _mac_system_dev() -> int | None:
    """Dispositivo del volumen de sistema sellado (macOS 10.15+), o None si no hay volumen aparte."""
    try:
        sys_dev = os.stat("/System").st_dev
        data_dev = os.stat("/System/Volumes/Data").st_dev
    except OSError:
        return None
    return sys_dev if sys_dev != data_dev else None


def mac_is_system_app(path: str, sys_dev: int | None = -1) -> bool:
    """Apps que vienen con macOS (Safari...): están en el volumen de sistema de solo lectura y no se pueden borrar."""
    if not IS_MAC:
        return False
    if sys_dev == -1:
        sys_dev = _mac_system_dev()
    if os.path.islink(path):
        real = os.path.realpath(path)
        return real.startswith(("/System/", "/private/var/")) or "Cryptexes" in real
    if path.startswith("/System/"):
        return True
    try:
        return sys_dev is not None and os.stat(path).st_dev == sys_dev
    except OSError:
        return False


def _mac_apps() -> list[InstalledApp]:
    import plistlib
    apps = []
    sys_dev = _mac_system_dev()
    for base in ("/Applications", os.path.join(HOME, "Applications"), "/Applications/Utilities"):
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for e in entries:
            if not e.name.endswith(".app") or not e.is_dir():
                continue
            info = {}
            try:
                with open(os.path.join(e.path, "Contents", "Info.plist"), "rb") as fh:
                    info = plistlib.load(fh)
            except Exception:  # noqa: BLE001
                pass
            name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or e.name[:-4])
            try:
                date = __import__("time").strftime("%Y%m%d", __import__("time").localtime(e.stat().st_mtime))
            except OSError:
                date = ""
            system = mac_is_system_app(e.path, sys_dev)
            apps.append(InstalledApp(name=name, publisher=str(info.get("CFBundleIdentifier", "")),
                                     version=str(info.get("CFBundleShortVersionString", "")), size=0,
                                     location=e.path, uninstall="" if system else "trash:" + e.path,
                                     install_date=date,
                                     source="macOS" if system else
                                     T("Usuario") if base.startswith(HOME) else T("Sistema")))
    return apps


def _linux_apps() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    out = _run(["dpkg-query", "-W", "-f=${Package}\t${Installed-Size}\t${Version}\t${Maintainer}\n"]) \
        if shutil.which("dpkg-query") else ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            size = int(parts[1]) * 1024 if parts[1].isdigit() else 0
            apps.append(InstalledApp(parts[0], parts[3] if len(parts) > 3 else "", parts[2], size, "",
                                     f"sudo apt remove {parts[0]}", "", "apt"))
    if not apps and shutil.which("rpm"):
        for line in _run(["rpm", "-qa", "--queryformat", "%{NAME}\t%{SIZE}\t%{VERSION}\t%{VENDOR}\n"]).splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                mgr = "dnf" if shutil.which("dnf") else "zypper" if shutil.which("zypper") else "rpm -e"
                cmd = f"sudo {mgr} remove {parts[0]}" if mgr != "rpm -e" else f"sudo rpm -e {parts[0]}"
                apps.append(InstalledApp(parts[0], parts[3] if len(parts) > 3 else "", parts[2],
                                         int(parts[1]) if parts[1].isdigit() else 0, "", cmd, "", "rpm"))
    if not apps and shutil.which("pacman"):
        name = ver = ""
        size = 0
        for line in _run(["pacman", "-Qi"], timeout=120).splitlines() + [""]:
            if line.startswith("Name"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version"):
                ver = line.split(":", 1)[1].strip()
            elif line.startswith("Installed Size"):
                val = line.split(":", 1)[1].strip().split()
                try:
                    mult = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}.get(val[1], 1)
                    size = int(float(val[0].replace(",", ".")) * mult)
                except (IndexError, ValueError):
                    size = 0
            elif not line.strip() and name:
                apps.append(InstalledApp(name, "", ver, size, "", f"sudo pacman -R {name}", "", "pacman"))
                name, ver, size = "", "", 0
    if shutil.which("flatpak"):
        for line in _run(["flatpak", "list", "--app", "--columns=name,application,version,size,installation"]).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                apps.append(InstalledApp(parts[0], parts[1], parts[2] if len(parts) > 2 else "",
                                         _parse_size(parts[3]) if len(parts) > 3 else 0,
                                         os.path.join(XDG_DATA, "flatpak", "app", parts[1])
                                         if len(parts) > 4 and parts[4] == "user" else
                                         os.path.join("/var/lib/flatpak/app", parts[1]),
                                         f"flatpak uninstall {parts[1]}", "", "flatpak"))
    if shutil.which("snap"):
        for line in _run(["snap", "list"]).splitlines()[1:]:
            parts = line.split()
            if parts:
                loc = os.path.join("/snap", parts[0])
                apps.append(InstalledApp(parts[0], parts[4] if len(parts) > 4 else "", parts[1] if len(parts) > 1 else "",
                                         0, loc, f"sudo snap remove {parts[0]}", "", "snap"))
    return apps


def _parse_size(txt: str) -> int:
    m = re.match(r"([\d.,]+)\s*([kMGT]?B)", txt.strip().replace("\xa0", " "))
    if not m:
        return 0
    mult = {"B": 1, "kB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4}[m.group(2)]
    return int(float(m.group(1).replace(",", ".")) * mult)


def list_installed_apps() -> list[InstalledApp]:
    if not IS_WIN:
        apps = _mac_apps() if IS_MAC else _linux_apps()
        return sorted(apps, key=lambda a: a.size, reverse=True)
    import winreg
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_WOW64_32KEY),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", 0),
    ]
    apps: dict[tuple[str, str], InstalledApp] = {}
    for hive, path, flag in keys:
        try:
            k = winreg.OpenKey(hive, path, 0, winreg.KEY_READ | flag)
        except OSError:
            continue
        with k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        def val(n, d=""):
                            try:
                                return winreg.QueryValueEx(sk, n)[0]
                            except OSError:
                                return d
                        name = str(val("DisplayName")).strip()
                        if not name or val("SystemComponent", 0) == 1 or val("ParentKeyName"):
                            continue
                        rtype = str(val("ReleaseType"))
                        if rtype in ("Update", "Hotfix", "Security Update"):
                            continue
                        loc = str(val("InstallLocation")).strip().strip('"')
                        app = InstalledApp(
                            name=name, publisher=str(val("Publisher")), version=str(val("DisplayVersion")),
                            size=int(val("EstimatedSize", 0) or 0) * 1024, location=loc,
                            uninstall=str(val("UninstallString")),
                            install_date=str(val("InstallDate")),
                            source=T("Usuario") if hive == winreg.HKEY_CURRENT_USER else T("Sistema"))
                        key = (name.lower(), app.version)
                        if key not in apps or app.size > apps[key].size:
                            apps[key] = app
                except OSError:
                    continue
    return sorted(apps.values(), key=lambda a: a.size, reverse=True)


def list_store_apps_dirs() -> list[str]:
    if not IS_WIN:
        return []
    p = os.path.join(LOCAL, "Packages")
    try:
        return [e.name for e in os.scandir(p) if e.is_dir()]
    except OSError:
        return []


_IGNORE_RESIDUE = {
    "microsoft", "windows", "packages", "temp", "programs", "connecteddevicesplatform", "d3dscache",
    "crashdumps", "comms", "history", "publishers", "virtualstore", "placeholdertilelogofolder",
    "peerdistrepub", "ssh", "package cache", "packagecache", "regid1991-06comMicrosoft".lower(),
    "microsoft help", "windowsapps", "common files", "windows defender", "windows mail",
    "windows media player", "windows nt", "windows photo viewer", "windows sidebar",
    "windowspowershell", "internet explorer", "modifiablewindowsapps", "reference assemblies",
    "msbuild", "uninstall information", "microsoft.net", "dotnet", "application data", "desktop",
    "documents", "start menu", "templates", "favorites", "ntuser", "usoshared", "usoprivate",
    "softwaredistribution", "ssh", "regid.1991-06.com.microsoft", "intel", "nvidia", "nvidia corporation",
    "amd", "realtek", "lenovo", "iconcache.db", "fontcache", "identities", "igfxcache",
    "pip", "npm-cache", "npm", "nuget", "yarn", "pnpm", "go-build", "uv", "tempfiles", "low",
    "google", "mozilla", "apple", "apple computer", "adobe", "oracle", "java", "python", "node",
    "github", "jetbrains", "programdata", "package", "cache", "caches", "logs", "lockdown",
    "mozilla maintenance service", "windows kits", "windows sdks", "sxs", "sxsback", "winsxs",
    "speech", "speech engines", "ssh", "openssh", "git", "dbg", "symbols",
}


def _tok(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@dataclass
class Residue:
    path: str
    size: int
    where: str


def find_residues(apps: list[InstalledApp], cancel: threading.Event | None = None,
                  min_size: int = 20 * 1024 * 1024,
                  progress: Callable[[str], None] | None = None) -> list[Residue]:
    """Carpetas de AppData/ProgramData/Program Files que no se parecen a ninguna app instalada.

    Es una heurística: el resultado son *posibles* residuos que el usuario debe revisar.
    """
    known: set[str] = set()
    words: set[str] = set()
    for a in apps:
        for s in (a.name, a.publisher, os.path.basename(a.location.rstrip("\\/"))):
            t = _tok(s)
            if len(t) >= 3:
                known.add(t)
            for w in re.split(r"[\s\-_.,()]+", s.lower()):
                w = _tok(w)
                if len(w) >= 4 and w not in {"microsoft", "windows", "version", "edition", "update",
                                              "runtime", "redistributable", "corporation", "software",
                                              "studio", "tools", "driver", "package", "for", "and"}:
                    words.add(w)
    for pkg in list_store_apps_dirs():
        words.update(_tok(x) for x in pkg.split(".") if len(_tok(x)) >= 4)
    # Ejecutables en PATH también cuentan como "instalados"
    for d in env("PATH").split(os.pathsep):
        for part in d.replace("/", "\\").split("\\"):
            t = _tok(part)
            if len(t) >= 4:
                words.add(t)

    def looks_installed(name: str) -> bool:
        t = _tok(name)
        if not t or name.lower() in _IGNORE_RESIDUE or t in {_tok(x) for x in _IGNORE_RESIDUE}:
            return True
        if name.startswith((".", "{", "$")) or name.lower().startswith(("microsoft", "windows", "msbuild", "nvidia", "intel")):
            return True
        if t in known or any(t in k or (len(k) >= 4 and k in t) for k in known):
            return True
        return any(w in t or (len(t) >= 4 and t in w) for w in words)

    if IS_WIN:
        bases = [(ROAMING, "AppData\\Roaming"), (LOCAL, "AppData\\Local"),
                 (os.path.join(LOCAL, "Programs"), "AppData\\Local\\Programs"),
                 (PROGRAMDATA, "ProgramData")] + [(p, os.path.basename(p)) for p in PROGRAM_FILES]
    elif IS_MAC:
        bases = [(os.path.join(MAC_LIB, "Application Support"), "Library/Application Support"),
                 (os.path.join(MAC_LIB, "Containers"), "Library/Containers"),
                 (os.path.join(MAC_LIB, "Group Containers"), "Library/Group Containers"),
                 (os.path.join(MAC_LIB, "Caches"), "Library/Caches"),
                 (os.path.join(MAC_LIB, "Preferences"), "Library/Preferences")]
    else:
        bases = [(XDG_CONFIG, "~/.config"), (XDG_DATA, "~/.local/share"),
                 (os.path.join(HOME, ".var", "app"), "~/.var/app (Flatpak)")]
    out: list[Residue] = []
    seen = set()
    for base, label in bases:
        try:
            entries = [e for e in os.scandir(base) if e.is_dir(follow_symlinks=False) and not _is_link_dir(e)]
        except OSError:
            continue
        for e in entries:
            if cancel is not None and cancel.is_set():
                return out
            if norm(e.path) in seen or looks_installed(e.name):
                continue
            seen.add(norm(e.path))
            if progress:
                progress(e.path)
            size, _ = dir_size(e.path, cancel)
            if size >= min_size:
                out.append(Residue(e.path, size, label))
    out.sort(key=lambda r: r.size, reverse=True)
    return out


def mac_app_running(path: str) -> bool:
    """Si la .app está abierta ahora mismo."""
    try:
        return subprocess.run(["pgrep", "-f", os.path.join(path, "Contents", "MacOS") + "/"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def mac_uninstall_app(path: str) -> None:
    """Manda una .app a la Papelera del usuario. Lanza excepción con un mensaje claro si no se puede.

    1. Como root: se mueve directamente a ~/.Trash del usuario.
    2. Finder (lo mismo que arrastrarla a la Papelera): pide la contraseña si la app es de root, como las de la
       App Store, y permite «Devolver». La primera vez macOS pregunta si se deja a la app controlar Finder.
    3. Si Finder no está permitido: se mueve con permisos de administrador (diálogo de contraseña de macOS).
    """
    path = path.rstrip("/")
    if mac_is_system_app(path):
        raise RuntimeError(T("{name} viene con macOS y no se puede desinstalar.", name=os.path.basename(path)))
    if not os.path.lexists(path):
        return
    if is_admin() and _move_to_user_trash(path):
        return
    ok, err = _finder(['set f to (POSIX file (item 1 of argv)) as alias',
                       'tell application "Finder" to delete f'], [path])
    if ok or not os.path.lexists(path):
        return
    if err == "cancel":
        raise RuntimeError(T("Cancelado."))
    dest = _user_trash_path(path)
    import shlex
    if dest:
        cmd = f"/bin/mv -f {shlex.quote(path)} {shlex.quote(dest)}"
    else:
        cmd = f"/bin/rm -rf {shlex.quote(path)}"
    ok2, err2 = _admin_shell(cmd, T("Desktop Free Space quiere desinstalar {name}.", name=os.path.basename(path)))
    if ok2 and not os.path.lexists(path):
        return
    if err2 == "cancel":
        raise RuntimeError(T("Cancelado."))
    detail = err2 or err
    if "Operation not permitted" in detail or "not permitted" in detail.lower():
        raise RuntimeError(T("macOS no deja a esta app modificar otras aplicaciones. Activa Desktop Free Space en "
                             "Ajustes del Sistema > Privacidad y seguridad > Gestión de apps (o Acceso total al "
                             "disco) y vuelve a intentarlo.") + f"\n\n{detail}")
    raise RuntimeError(detail or T("No se pudo mover a la Papelera."))


def open_privacy_settings(pane: str = "full_disk") -> None:
    """macOS: abre Ajustes del Sistema en la sección de privacidad indicada."""
    url = {"full_disk": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
           "app_management": "x-apple.systempreferences:com.apple.preference.security?Privacy_AppBundles",
           "automation": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation"}[pane]
    subprocess.Popen(privs.as_user_cmd(["open", url]))


def mac_full_disk_access() -> bool:
    """macOS: si la app tiene «Acceso total al disco» (sin él no ve Mail, Safari, la Papelera, Containers...)."""
    if not IS_MAC:
        return True
    probes = [os.path.join(HOME, "Library", "Safari"), os.path.join(HOME, ".Trash"),
              "/Library/Application Support/com.apple.TCC"]
    seen = False
    for pth in probes:
        if not os.path.exists(pth):
            continue
        seen = True
        try:
            os.listdir(pth)
            return True
        except PermissionError:
            continue
        except OSError:
            continue
    return not seen


def run_uninstaller(cmd: str) -> None:
    """Windows: abre el desinstalador oficial. macOS: manda la .app a la Papelera.
    Linux: no se ejecuta nada aquí (la interfaz muestra y copia el comando)."""
    if not cmd:
        raise ValueError(T("Esta aplicación no tiene desinstalador registrado."))
    if cmd.startswith("trash:"):
        if IS_MAC:
            mac_uninstall_app(cmd[6:])
            return
        from send2trash import send2trash
        send2trash(cmd[6:])
        return
    if not IS_WIN:
        raise ValueError(cmd)
    subprocess.Popen(cmd, shell=True)


# --------------------------------------------------------------------------
# Ajustes y actualizaciones automáticas (releases de GitHub)
# --------------------------------------------------------------------------
UPDATE_REPO = "crazyramirez/desktop-free-space"
UPDATE_ASSETS = {"win": "DesktopFreeSpace-Windows.exe", "win-installer": "DesktopFreeSpace-Setup.exe",
                 "mac": "DesktopFreeSpace-macOS.dmg", "linux": "DesktopFreeSpace-Linux-x86_64.tar.gz",
                 "linux-deb": "DesktopFreeSpace-Linux-amd64.deb"}


def install_kind(exe: str | None = None) -> str:
    """Cómo está instalada la app: clave de UPDATE_ASSETS que le corresponde."""
    exe = os.path.abspath(exe or sys.executable)
    if IS_WIN:
        # El instalador (Inno Setup) deja unins000.exe junto al programa
        return "win-installer" if os.path.exists(os.path.join(os.path.dirname(exe), "unins000.exe")) else "win"
    if IS_MAC:
        return "mac"
    if exe.startswith("/opt/desktop-free-space/") or not os.access(os.path.dirname(exe), os.W_OK):
        return "linux-deb"
    return "linux"


def config_dir() -> str:
    if IS_WIN:
        base = ROAMING
    elif IS_MAC:
        base = os.path.join(MAC_LIB, "Application Support")
    else:
        base = XDG_CONFIG
    return os.path.join(base, "DesktopFreeSpace")


def load_settings() -> dict:
    try:
        with open(os.path.join(config_dir(), "settings.json"), encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    try:
        os.makedirs(config_dir(), exist_ok=True)
        privs.fix_owner(config_dir())
        tmp = os.path.join(config_dir(), "settings.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, os.path.join(config_dir(), "settings.json"))
        privs.fix_owner(os.path.join(config_dir(), "settings.json"))
    except OSError:
        pass


def freed_stats() -> tuple[int, str]:
    """Total de bytes liberados con la app y fecha (AAAA-MM-DD) desde la que se cuenta."""
    s = load_settings()
    since = s.get("freed_since")
    if not since:
        import datetime
        since = datetime.date.today().isoformat()
        s["freed_since"] = since
        s.setdefault("freed_total", 0)
        save_settings(s)
    try:
        total = max(0, int(s.get("freed_total", 0)))
    except (TypeError, ValueError):
        total = 0
    return total, since


def add_freed(nbytes: int) -> int:
    """Suma espacio realmente liberado (borrado definitivo, Papelera vaciada, modelos eliminados)."""
    freed_stats()
    s = load_settings()
    try:
        total = max(0, int(s.get("freed_total", 0)))
    except (TypeError, ValueError):
        total = 0
    if nbytes > 0:
        total += int(nbytes)
        s["freed_total"] = total
        save_settings(s)
    return total


def parse_version(v: str) -> tuple[int, int, int]:
    nums = [int(n) for n in re.findall(r"\d+", v or "")[:3]]
    nums += [0] * (3 - len(nums))
    return nums[0], nums[1], nums[2]


@dataclass
class UpdateInfo:
    version: str          # "2.3.0"
    notes: str
    html_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    digest: str = ""      # "sha256:..."


_SSL_CTX = None
UPDATE_ERROR = ""  # por qué falló el último latest_release() (para mostrarlo al usuario)


def _ssl_context():
    """Contexto HTTPS con certificados que existan en este equipo.

    El Python empaquetado en macOS (y a veces en Linux) busca los certificados raíz en la ruta del equipo donde se
    compiló, que no existe en el del usuario: sin esto todas las conexiones HTTPS fallan («sin conexión»).
    Se usan los de certifi (incluidos en la app) más los del sistema. En Windows basta el almacén del sistema."""
    global _SSL_CTX
    if _SSL_CTX is not None:
        return _SSL_CTX
    import ssl
    ctx = ssl.create_default_context()
    if not IS_WIN:
        try:
            import certifi
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:  # noqa: BLE001
            pass
        for cafile in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                       "/etc/ssl/ca-bundle.pem"):
            if os.path.isfile(cafile):
                try:
                    ctx.load_verify_locations(cafile=cafile)
                except Exception:  # noqa: BLE001
                    pass
    _SSL_CTX = ctx
    return ctx


def _urlopen(req, timeout: float):
    import urllib.request
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


def _net_error(e: BaseException) -> str:
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 403:
            return T("GitHub ha limitado las consultas desde tu conexión. Inténtalo dentro de un rato.")
        if e.code == 404:
            return T("Ahora mismo no hay ninguna versión publicada (puede estar publicándose una nueva).")
        return f"HTTP {e.code}"
    reason = getattr(e, "reason", None) or e
    return str(reason)


def latest_release(timeout: float = 8.0) -> UpdateInfo | None:
    """Última release publicada. Sin red, límite de la API o respuesta rara: None (y UPDATE_ERROR dice por qué)."""
    global UPDATE_ERROR
    import urllib.request
    UPDATE_ERROR = ""
    url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "DesktopFreeSpace-updater",
                                               "Accept": "application/vnd.github+json"})
    try:
        with _urlopen(req, timeout) as r:
            data = json.load(r)
        tag = str(data.get("tag_name", ""))
        if not re.match(r"^[vV]?\d+\.\d+\.\d+", tag):
            return None
        info = UpdateInfo(tag.lstrip("vV"), str(data.get("body") or ""), str(data.get("html_url") or ""))
        want = UPDATE_ASSETS[install_kind()]
        for a in data.get("assets") or []:
            if a.get("name") == want:
                info.asset_name = want
                info.asset_url = str(a.get("browser_download_url") or "")
                info.asset_size = int(a.get("size") or 0)
                info.digest = str(a.get("digest") or "")
        return info
    except Exception as e:  # noqa: BLE001
        UPDATE_ERROR = _net_error(e)
        return None


def check_update(current: str, timeout: float = 8.0) -> UpdateInfo | None:
    """La última release si es más nueva que `current`; si no (o sin conexión), None."""
    info = latest_release(timeout)
    if info is None or parse_version(info.version) <= parse_version(current):
        return None
    return info


def download_update(info: UpdateInfo, progress: Callable[[int, int], None] | None = None,
                    cancel: threading.Event | None = None) -> str:
    """Descarga el instalable a una carpeta temporal y comprueba su SHA-256. Devuelve la ruta."""
    import hashlib
    import tempfile
    import urllib.request
    if not info.asset_url:
        raise RuntimeError(T("Esta versión no trae descarga para tu sistema."))
    if not info.digest.lower().startswith("sha256:"):
        raise RuntimeError(T("La descarga no trae huella SHA-256, así que no se instala por seguridad."))
    expected = info.digest.split(":", 1)[1].strip().lower()
    folder = tempfile.mkdtemp(prefix="dfs-update-")
    path = os.path.join(folder, info.asset_name)
    h = hashlib.sha256()
    req = urllib.request.Request(info.asset_url, headers={"User-Agent": "DesktopFreeSpace-updater"})
    done = 0
    try:
        with _urlopen(req, 30) as r, open(path, "wb") as fh:
            total = int(r.headers.get("Content-Length") or info.asset_size or 0)
            while True:
                if cancel is not None and cancel.is_set():
                    raise RuntimeError(T("Descarga cancelada."))
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if h.hexdigest() != expected:
            raise RuntimeError(T("La huella SHA-256 no coincide: la descarga está dañada o no es la oficial."))
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _mac_bundle() -> str | None:
    p = os.path.abspath(sys.executable)
    while p and p != "/":
        if p.endswith(".app"):
            return p
        p = os.path.dirname(p)
    return None


# Espera a que se cierre la app, como mucho 2 min, sin bucles (Wait-Process de PowerShell).
_WIN_WAIT = [
    'powershell -NoProfile -NonInteractive -WindowStyle Hidden -Command '
    '"Wait-Process -Id %PID% -Timeout 120 -ErrorAction SilentlyContinue" >nul 2>nul '
    # por si PowerShell no está disponible
    "|| ping -n 3 127.0.0.1 >nul",
]

# CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP. Nunca DETACHED_PROCESS: sin consola propia, cada tasklist/findstr
# abriría su propia ventana visible.
_WIN_SCRIPT_FLAGS = 0x08000000 | 0x00000200


def _win_update_script(new: str, exe: str, pid: int) -> str:
    return "\r\n".join([
        "@echo off",
        "setlocal",
        f'set "PID={pid}"',
        f'set "NEW={new}"',
        f'set "EXE={exe}"',
    ] + _WIN_WAIT + [
        'if not exist "%EXE%" goto cleanup',
        "set /a N=0",
        ":retry",
        'if exist "%EXE%.old" del /f /q "%EXE%.old" >nul 2>nul',
        'move /y "%EXE%" "%EXE%.old" >nul 2>nul',
        'if exist "%EXE%" goto again',
        'move /y "%NEW%" "%EXE%" >nul 2>nul',
        'if exist "%EXE%" goto run',
        'move /y "%EXE%.old" "%EXE%" >nul 2>nul',
        ":again",
        "set /a N+=1",
        "if %N% lss 15 (ping -n 2 127.0.0.1 >nul & goto retry)",
        ":run",
        'start "" "%EXE%"',
        "goto end",
        ":cleanup",
        'del /f /q "%NEW%" >nul 2>nul',
        ":end",
        '(goto) 2>nul & del "%~f0"',
    ]) + "\r\n"


def _dir_writable(folder: str) -> bool:
    """Comprobación real (os.access no mira los permisos NTFS)."""
    probe = os.path.join(folder, f".dfs-write-test-{os.getpid()}")
    try:
        with open(probe, "wb"):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def apply_update(path: str, exe: str | None = None, pid: int | None = None) -> str:
    """Instala la descarga. Devuelve 'restart' (cerrar la app para terminar) u 'opened' (se abrió el instalador
    para que lo termine el usuario). Lanza excepción si no se puede."""
    exe = os.path.abspath(exe or sys.executable)
    if IS_WIN and path.lower().endswith("-setup.exe"):
        # Versión instalada: el instalador en modo silencioso sustituye la instalación y reabre la app
        import tempfile
        pid = pid or os.getpid()
        script = os.path.join(tempfile.gettempdir(), f"dfs-update-{pid}.cmd")
        with open(script, "w", encoding="mbcs", errors="replace") as fh:
            fh.write("\r\n".join([
                "@echo off",
                f'set "PID={pid}"',
                *_WIN_WAIT,
                f'"{path}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /RELAUNCH',
                '(goto) 2>nul & del "%~f0"',
            ]) + "\r\n")
        subprocess.Popen(["cmd", "/c", script], creationflags=_WIN_SCRIPT_FLAGS, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "restart"
    if IS_LINUX and path.endswith(".deb"):
        # Instalada con el .deb (en /opt, sin permisos de escritura): lo abre el instalador de paquetes del sistema
        subprocess.Popen(["xdg-open", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return "opened"
    if IS_WIN:
        import tempfile
        if not _dir_writable(os.path.dirname(exe)):
            raise RuntimeError(T("No tengo permiso para escribir en {path}. Mueve la app a otra carpeta "
                                 "(por ejemplo Documentos) o usa el instalador DesktopFreeSpace-Setup.exe.",
                                 path=os.path.dirname(exe)))
        pid = pid or os.getpid()
        script = os.path.join(tempfile.gettempdir(), f"dfs-update-{pid}.cmd")
        with open(script, "w", encoding="mbcs", errors="replace") as fh:
            fh.write(_win_update_script(path, exe, pid))
        subprocess.Popen(["cmd", "/c", script], creationflags=_WIN_SCRIPT_FLAGS, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "restart"
    if IS_LINUX:
        import tarfile
        new = exe + ".new"
        with tarfile.open(path, "r:gz") as tf:
            member = next((m for m in tf.getmembers() if m.isfile() and
                           os.path.basename(m.name) == "DesktopFreeSpace"), None)
            if member is None:
                raise RuntimeError(T("El paquete no contiene el programa."))
            src = tf.extractfile(member)
            with open(new, "wb") as out:
                shutil.copyfileobj(src, out)
        os.chmod(new, 0o755)
        os.replace(new, exe)
        return "restart"
    # macOS
    mnt = None
    try:
        out = subprocess.run(["hdiutil", "attach", "-nobrowse", "-noautoopen", path], capture_output=True,
                             text=True, timeout=180).stdout
        mnt = next((ln.split("\t")[-1].strip() for ln in out.splitlines() if "/Volumes/" in ln), None)
        bundle = _mac_bundle()
        app = os.path.join(mnt, "DesktopFreeSpace.app") if mnt else None
        if not (bundle and app and os.path.isdir(app) and os.access(os.path.dirname(bundle), os.W_OK)):
            if mnt:
                subprocess.run(["hdiutil", "detach", mnt, "-quiet"], capture_output=True, timeout=60)
                mnt = None
            subprocess.Popen(["open", path])
            return "opened"
        try:
            st = os.stat(bundle)
        except OSError:
            st = None
        r = subprocess.run(["ditto", app, bundle], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or T("No se pudo copiar la nueva versión."))
        if st is not None and is_admin() and st.st_uid != 0:
            # como root, ditto deja los archivos nuevos a nombre de root: se devuelven a su dueño
            subprocess.run(["chown", "-R", f"{st.st_uid}:{st.st_gid}", bundle], capture_output=True, timeout=120)
        return "restart"
    finally:
        if mnt:
            subprocess.run(["hdiutil", "detach", mnt, "-quiet"], capture_output=True, timeout=60)


def relaunch_after_update() -> None:
    """Linux y macOS: arranca la versión nueva. En Windows lo hace el script al cerrarse la app."""
    if IS_LINUX:
        os.execv(sys.executable, [sys.executable])
    elif IS_MAC:
        bundle = _mac_bundle()
        if bundle and is_admin():
            # sigue como administrador: se lanza el ejecutable nuevo directamente (`open` la abriría sin permisos)
            subprocess.Popen([sys.executable], env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                             close_fds=True, start_new_session=True)
        elif bundle:
            subprocess.Popen(["open", "-n", bundle])
