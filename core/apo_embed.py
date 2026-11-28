# -*- coding: utf-8 -*-
"""内置 Equalizer APO 实现：由本程序的代码直接注册并控制，无需安装向导。

与「内置一个安装包」的区别
---------------------------
程序自带的是 Equalizer APO 1.4.2 官方**未修改的实现文件本身**
（EqualizerAPO.dll 及其运行依赖 + config 模板），没有任何 .exe 安装程序。
启用时由本模块用 winreg 直接写 Windows 要求的注册表项：

  HKLM\\SOFTWARE\\Classes\\CLSID\\{EACD2258-...}\\InprocServer32   (Pre-Mix)
  HKLM\\SOFTWARE\\Classes\\CLSID\\{EC1CC9CE-...}\\InprocServer32   (Post-Mix)
  HKLM\\SOFTWARE\\EqualizerAPO                                  (InstallPath / ConfigPath)
  ...\\MMDevices\\Audio\\Render\\{设备}\\FxProperties
        {d04e05a6-...},5 = Pre-Mix CLSID   (SFX, 混音前)
        {d04e05a6-...},7 = Post-Mix CLSID  (EFX, 混音后)
  HKLM\\SOFTWARE\\EqualizerAPO\\Child APOs\\{设备}                (APO 初始化参数)

这些键值全部照抄官方 DeviceSelector 在本机写入的真实结构。之后
core/eq_apo.py 直接写 config.txt 的 Preamp 行，APO 会自动热重载。

必须说清楚的技术边界：APO DLL 由 Windows 音频引擎加载，用户态程序拿不到
全局输出 PCM 流，所以「在自己进程里直接调用它做实时增益」在 Windows 上不
成立。这里做到的「直接调用」是：实现文件内置、注册/挂载/卸载/配置全部由
本程序代码直接完成，不经过任何安装程序、不下载、不依赖第三方工具。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import sys
import tempfile
import winreg
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

# ------------------------------------------------------------------ 常量
PREMIX_CLSID = "{EACD2258-FCAC-4FF4-B36D-419E924A6D79}"   # 挂在 ,5 (SFX)
POSTMIX_CLSID = "{EC1CC9CE-FAED-4822-828A-82A81A6F018F}"  # 挂在 ,7 (EFX)
FX_KEY = "{d04e05a6-594b-4fb6-a80d-01af5eed7d1d}"
CLASSES = r"SOFTWARE\Classes\CLSID"
REG_EQ = r"SOFTWARE\EqualizerAPO"
MM_RENDER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
APO_REG_ROOT = REG_EQ + r"\Child APOs"
PROP_DEVICE_DESC = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
PROP_FRIENDLY = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"

APO_DIR = Path(r"C:\Program Files\EqualizerAPO")
CANDIDATE_CONFIGS = [
    APO_DIR / "config" / "config.txt",
    Path(r"C:\Program Files (x86)\EqualizerAPO\config\config.txt"),
    Path.home() / "AppData" / "Roaming" / "EqualizerAPO" / "config" / "config.txt",
]

# 官方实现文件（从 EqualizerAPO-x64-1.4.2.exe 中按原样提取，未修改）
PAYLOAD_FILES = (
    "EqualizerAPO.dll", "fftw3f.dll", "sndfile.dll",
    "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
    "vcruntime140.dll", "vcruntime140_1.dll",
    "config/config.txt", "config/example.txt",
)
PAYLOAD_SHA_NOTE = "Equalizer APO 1.4.2 官方发布包，SHA-256 7403be7427bbe1936a40dded082829b6e217fc4f5990fee5cba501f0ae055afa"
UPSTREAM_URL = "https://sourceforge.net/projects/equalizerapo/files/1.4.2/"

STATE_DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "LuckyVolumeBooster"
STAGE_DIR = STATE_DIR / "apo"
PLAN_PATH = STATE_DIR / "apo_plan.json"
RESULT_PATH = STATE_DIR / "apo_result.json"
BACKUP_PATH = STATE_DIR / "apo_backup.json"


# ------------------------------------------------------------------ 资源
def payload_root() -> Optional[Path]:
    """定位随程序打包的 APO 实现目录。"""
    roots: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass) / "apo")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        roots += [exe_dir / "apo", exe_dir / "assets" / "apo"]
    roots.append(Path(__file__).resolve().parent.parent / "assets" / "apo")
    for root in roots:
        if (root / "EqualizerAPO.dll").is_file():
            return root
    return None


def payload_ready() -> bool:
    root = payload_root()
    return bool(root and all((root / rel).is_file() for rel in PAYLOAD_FILES))


def payload_size_mb() -> float:
    root = payload_root()
    if not root:
        return 0.0
    total = 0
    for rel in PAYLOAD_FILES:
        p = root / rel
        if p.is_file():
            total += p.stat().st_size
    return total / 1024 / 1024


def stage_payload() -> Optional[Path]:
    """把实现文件复制到稳定目录，供提权后的第二个进程使用。

    onefile 程序每次启动会重新解压到不同的 _MEIPASS，所以不能直接把
    _MEIPASS 路径写进计划里。
    """
    src = payload_root()
    if src is None:
        return None
    try:
        STAGE_DIR.mkdir(parents=True, exist_ok=True)
        for rel in PAYLOAD_FILES:
            s = src / rel
            d = STAGE_DIR / rel
            d.parent.mkdir(parents=True, exist_ok=True)
            if not d.is_file() or d.stat().st_size != s.stat().st_size:
                shutil.copy2(s, d)
        return STAGE_DIR
    except Exception:
        return None


# ------------------------------------------------------------------ 注册表小工具
def _open(path: str, create: bool = False, root=winreg.HKEY_LOCAL_MACHINE):
    if create:
        return winreg.CreateKey(root, path)
    return winreg.OpenKey(root, path)


def _get_str(path: str, name: str = "") -> Optional[str]:
    try:
        with _open(path) as k:
            value, _ = winreg.QueryValueEx(k, name)
        return str(value)
    except OSError:
        return None


def _set_str(path: str, value: str, name: str = "") -> None:
    with _open(path, create=True) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _delete_value(path: str, name: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def _delete_key(path: str) -> None:
    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, path)
    except OSError:
        pass


def _key_exists(path: str) -> bool:
    try:
        with _open(path):
            return True
    except OSError:
        return False


# ------------------------------------------------------------------ 检测
def is_installed() -> bool:
    """CLSID 是否指向内置 APO DLL，且文件确实存在。"""
    if not (APO_DIR / "EqualizerAPO.dll").is_file():
        return False
    path = f"{CLASSES}\\{PREMIX_CLSID}\\InprocServer32"
    val = _get_str(path)
    return bool(val and val.lower() == str(APO_DIR / "EqualizerAPO.dll").lower())


def config_file() -> Optional[Path]:
    for p in CANDIDATE_CONFIGS:
        if p.is_file():
            return p
    return None


def _device_name(guid: str) -> str:
    key = f"{MM_RENDER}\\{guid}\\Properties"
    for prop in (PROP_DEVICE_DESC, PROP_FRIENDLY):
        val = _get_str(key, prop)
        if val and val.strip():
            return val.strip()
    return guid[:8]


def _device_state(guid: str) -> int:
    """DeviceState 低 4 位：1=在用 2=禁用 4=不存在 8=拔出。"""
    try:
        with _open(f"{MM_RENDER}\\{guid}") as k:
            value, _ = winreg.QueryValueEx(k, "DeviceState")
        return int(value) & 0x0F
    except (OSError, ValueError, TypeError):
        return 0


def device_has_apo(guid: str) -> bool:
    fx = f"{MM_RENDER}\\{guid}\\FxProperties"
    val = _get_str(fx, f"{FX_KEY},5")
    return bool(val and val.upper() == PREMIX_CLSID.upper())


def list_render_devices() -> List[Dict]:
    """所有播放设备：[{guid,name,state,apo}]，state=1 表示在用。"""
    out: List[Dict] = []
    try:
        with _open(MM_RENDER) as k:
            i = 0
            while True:
                try:
                    guid = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if not guid.startswith("{"):
                    continue
                out.append({
                    "guid": guid,
                    "name": _device_name(guid),
                    "state": _device_state(guid),
                    "apo": device_has_apo(guid),
                })
    except OSError:
        return []
    out.sort(key=lambda d: (d["state"] != 1, not d["apo"], d["name"]))
    return out


def enabled_devices() -> List[Tuple[str, int]]:
    return [(d["name"], d["state"]) for d in list_render_devices() if d["apo"]]


def active_device_count() -> int:
    return sum(1 for _, state in enabled_devices() if state == 1)


def status_summary() -> str:
    if not is_installed():
        size = payload_size_mb()
        tail = f"内置实现 {size:.1f} MB（APO DLL + 依赖）" if size else "内置实现缺失"
        return f"未注入 · {tail}，点下方按钮由本程序直接注册"
    devices = enabled_devices()
    if not devices:
        return "已注册 · 但还没有播放设备挂上 APO，请重新注入"
    live = [name for name, state in devices if state == 1]
    if live:
        return f"已就绪 · {len(live)} 个在用设备已挂载（如 {live[0][:22]}）"
    return f"已挂载 {len(devices)} 个设备，但当前都不在用"


# ------------------------------------------------------------------ 提权
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_SHOWNORMAL = 1
ERROR_CANCELLED = 1223
WAIT_TIMEOUT = 0x00000102
STILL_ACTIVE = 259


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def run_elevated(exe: Path, params: str = "", cwd: Optional[Path] = None,
                 timeout: int = 300) -> Tuple[bool, int, str]:
    """以管理员身份运行并等待结束。用户拒绝 UAC 时返回 cancelled。"""
    if not hasattr(ctypes, "windll"):
        return False, -1, "当前系统不支持提权"
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = str(exe)
    info.lpParameters = params or None
    info.lpDirectory = str(cwd) if cwd else None
    info.nShow = SW_SHOWNORMAL

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        code = ctypes.get_last_error()
        if code == ERROR_CANCELLED:
            return False, -1, "cancelled"
        return False, -1, f"提权启动失败（错误码 {code}）"
    handle = info.hProcess
    if not handle:
        return False, -1, "未能获取进程句柄"
    try:
        if kernel32.WaitForSingleObject(handle, timeout * 1000) == WAIT_TIMEOUT:
            return False, -1, "操作超时"
        code = wintypes.DWORD(STILL_ACTIVE)
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return True, int(code.value), ""
    finally:
        kernel32.CloseHandle(handle)


def self_command(plan_path: Path) -> Tuple[Path, str]:
    """构造「以管理员运行本程序自身、只执行注册表计划」的命令行。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable), f'--apo-apply "{plan_path}" --nosplash'
    script = Path(__file__).resolve().parent.parent / "main.py"
    return Path(sys.executable), f'"{script}" --apo-apply "{plan_path}" --nosplash'


# ------------------------------------------------------------------ 计划 / 执行
def _load_backup() -> Dict:
    try:
        return json.loads(BACKUP_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_backup(data: Dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _backup_fx(guid: str, backup: Dict) -> None:
    fx = f"{MM_RENDER}\\{guid}\\FxProperties"
    saved = {}
    for n in (f"{FX_KEY},5", f"{FX_KEY},7"):
        try:
            with _open(fx) as k:
                value, typ = winreg.QueryValueEx(k, n)
            if typ == winreg.REG_BINARY:
                saved[n] = {"type": "binary", "value": base64.b64encode(value).decode()}
            else:
                saved[n] = {"type": "str", "value": str(value)}
        except OSError:
            saved[n] = None
    backup.setdefault("devices", {})[guid] = saved


def _register_clsids(dll_path: str) -> None:
    for clsid, desc in ((PREMIX_CLSID, "EqualizerAPO Pre-Mix Class"),
                        (POSTMIX_CLSID, "EqualizerAPO Post-Mix Class")):
        _set_str(f"{CLASSES}\\{clsid}", desc)
        _set_str(f"{CLASSES}\\{clsid}\\InprocServer32", dll_path)
        _set_str(f"{CLASSES}\\{clsid}\\InprocServer32", "Both", "ThreadingModel")


def _register_device(guid: str) -> None:
    fx = f"{MM_RENDER}\\{guid}\\FxProperties"
    _set_str(fx, PREMIX_CLSID, f"{FX_KEY},5")
    _set_str(fx, POSTMIX_CLSID, f"{FX_KEY},7")
    child = f"{APO_REG_ROOT}\\{guid}"
    for i in (1, 2, 5, 6, 7):
        _set_str(child, "!VALUE", f"{FX_KEY},{i}")
    _set_str(child, "", "PreMixChild")
    _set_str(child, "", "PostMixChild")
    _set_str(child, "false", "AllowSilentBufferModification")
    _set_str(child, "2", "Version")


def _copy_implementation(stage: Path) -> None:
    APO_DIR.mkdir(parents=True, exist_ok=True)
    (APO_DIR / "config").mkdir(parents=True, exist_ok=True)
    for rel in PAYLOAD_FILES:
        if rel.startswith("config/"):
            # 不要覆盖用户已有的均衡器配置
            dst = APO_DIR / rel
            if dst.is_file():
                continue
        shutil.copy2(stage / rel, APO_DIR / rel)


def apply_plan(plan: Dict, log: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
    """执行注册表计划。**只在提权后的进程里调用**。"""
    def tell(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    action = plan.get("action")
    backup = _load_backup()

    if action == "inject":
        stage = Path(plan["payload_dir"])
        if not (stage / "EqualizerAPO.dll").is_file():
            return False, "内置实现文件缺失，无法注册"
        if not is_admin():
            return False, "没有管理员权限，注册表写入被拒绝"
        tell("正在写入内置 APO 实现文件…")
        _copy_implementation(stage)
        dll = str(APO_DIR / "EqualizerAPO.dll")
        tell("正在注册 Pre-Mix / Post-Mix COM 组件…")
        _register_clsids(dll)
        _set_str(REG_EQ, str(APO_DIR), "InstallPath")
        _set_str(REG_EQ, str(APO_DIR / "config"), "ConfigPath")
        _set_str(REG_EQ, "false", "EnableTrace")
        _set_str(REG_EQ, "Lucky Volume Booster", "Start Menu Folder")

        guids: List[str] = plan.get("devices") or [
            d["guid"] for d in list_render_devices() if d["state"] == 1
        ]
        if not guids:
            return False, "没有找到可用的播放设备"
        backup.setdefault("created_clsids", True)
        for guid in guids:
            _backup_fx(guid, backup)
            tell(f"正在为播放设备挂载 APO：{guid[:8]}…")
            _register_device(guid)
        backup["created_by"] = "LuckyVolumeBooster"
        _save_backup(backup)
        return True, (f"已用内置实现注册 APO，并为 {len(guids)} 个播放设备挂载滤镜。"
                      "重启电脑（或重启音频服务）后生效")

    if action == "undo":
        if not is_admin():
            return False, "没有管理员权限，无法还原注册表"
        saved = backup.get("devices", {})
        tell("正在还原设备原始音效注册…")
        for guid, values in saved.items():
            fx = f"{MM_RENDER}\\{guid}\\FxProperties"
            for name, item in (values or {}).items():
                if item is None:
                    _delete_value(fx, name)
                elif item.get("type") == "binary":
                    try:
                        with _open(fx, create=True) as k:
                            winreg.SetValueEx(k, name, 0, winreg.REG_BINARY,
                                              base64.b64decode(item["value"]))
                    except Exception:
                        pass
                else:
                    _set_str(fx, item.get("value", ""), name)
            _delete_key(f"{APO_REG_ROOT}\\{guid}")
        if backup.get("created_clsids"):
            for clsid in (PREMIX_CLSID, POSTMIX_CLSID):
                _delete_key(f"{CLASSES}\\{clsid}\\InprocServer32")
                _delete_key(f"{CLASSES}\\{clsid}")
        for name in ("InstallPath", "ConfigPath", "EnableTrace", "Start Menu Folder"):
            _delete_value(REG_EQ, name)
        BACKUP_PATH.unlink(missing_ok=True)
        return True, "已还原设备原始音效注册并移除 APO 组件注册（实现文件保留）"

    return False, f"未知的注册计划：{action}"


def run_apply_cli(plan_path: str) -> int:
    """提权后的隐藏入口：读计划 → 写注册表 → 写结果文件 → 立即退出。"""
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        RESULT_PATH.write_text(json.dumps({"ok": False, "msg": f"计划读取失败：{exc}"},
                                         ensure_ascii=False), encoding="utf-8")
        return 1
    ok, msg = apply_plan(plan)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        RESULT_PATH.write_text(json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False),
                               encoding="utf-8")
    except Exception:
        pass
    return 0 if ok else 1


def _run_with_elevation(action: str, devices: List[str],
                        progress: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
    def tell(msg: str) -> None:
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    if is_admin():
        ok, msg = apply_plan({"action": action, "payload_dir": str(stage_payload() or ""),
                              "devices": devices}, tell)
        return ok, msg

    tell("正在准备内置实现文件…")
    stage = stage_payload()
    if stage is None:
        return False, "内置 APO 实现文件缺失，请重新下载完整版本"
    plan = {"action": action, "payload_dir": str(stage), "devices": devices}
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PLAN_PATH.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        RESULT_PATH.unlink(missing_ok=True)
    except Exception as exc:
        return False, f"无法写入注册计划：{exc}"

    tell("请在「用户账户控制」窗口点击「是」…")
    exe, params = self_command(PLAN_PATH)
    ok, code, err = run_elevated(exe, params, exe.parent, timeout=180)
    if not ok:
        return False, "已取消（修改系统音效注册需要管理员权限）" if err == "cancelled" else f"操作失败：{err}"
    try:
        result = json.loads(RESULT_PATH.read_text(encoding="utf-8"))
        return bool(result.get("ok")), str(result.get("msg", ""))
    except Exception:
        return False, f"注册进程已结束（退出码 {code}），但没有返回结果"


def inject(devices: Optional[List[str]] = None,
           progress: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
    """用内置实现注册 APO 并为播放设备挂载滤镜。默认挂载所有在用设备。"""
    if not payload_ready():
        return False, "内置 APO 实现文件不完整"
    return _run_with_elevation("inject", devices or [], progress)


def undo(progress: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
    """撤销本程序写入的注册，恢复设备原始音效设置。"""
    return _run_with_elevation("undo", [], progress)


def implementation_info() -> str:
    root = payload_root()
    if not root:
        return "内置实现目录未找到"
    lines = [f"内置实现目录：{root}", f"文件数：{len(PAYLOAD_FILES)}  体积：{payload_size_mb():.1f} MB", ""]
    for rel in PAYLOAD_FILES:
        p = root / rel
        if p.is_file():
            lines.append(f"  {rel:<28} {p.stat().st_size / 1024:>8.0f} KB")
    lines += ["", "官方未修改二进制，GPL-2.0；源码见 " + UPSTREAM_URL]
    return "\n".join(lines)
