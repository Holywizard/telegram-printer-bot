import ctypes
import json
import os
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk

DEFAULT_PRINTER_OPTION = "Default Printer"
SHORTCUT_NAME = "RemotePrinter.lnk"
SHOW_WINDOW_EVENT_NAME = "Local\\TelegramRemotePrinterBot_ShowWindow_v1"

EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000


def create_show_window_event():
    """Create a manual/auto-reset Windows event for the first instance to listen on."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # bManualReset=False (auto-resets after WaitForSingleObject), bInitialState=False
    handle = kernel32.CreateEventW(None, False, False, SHOW_WINDOW_EVENT_NAME)
    return handle or None


def signal_show_window_event() -> bool:
    """Signal the running first instance to show its status window."""
    if os.name != "nt":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    kernel32.SetEvent.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_WINDOW_EVENT_NAME)
    if not handle:
        return False
    try:
        return bool(kernel32.SetEvent(handle))
    finally:
        kernel32.CloseHandle(handle)


def is_show_window_signaled(event_handle) -> bool:
    """Non-blocking check (0 ms timeout) for whether another instance requested the window."""
    if os.name != "nt" or not event_handle:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    return kernel32.WaitForSingleObject(event_handle, 0) == WAIT_OBJECT_0


def get_app_dir() -> str:
    """Return the folder where the .exe (or .py script during testing) lives."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_config_path() -> str:
    return os.path.join(get_app_dir(), "config.json")


def clear_saved_config() -> None:
    """Delete all saved values in config.json while keeping an empty JSON object."""
    config_path = get_config_path()
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump({}, f, indent=2)


def get_launch_target() -> tuple[str, str]:
    """
    Return (target_path, arguments) for the Windows Startup shortcut.
    When frozen as an .exe, target_path is the .exe itself.
    When running as a .py script, target_path is pythonw.exe (or python.exe) and arg is main.py.
    """
    if getattr(sys, "frozen", False):
        return sys.executable, ""

    main_script = os.path.join(get_app_dir(), "main.py")
    python_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(python_dir, "pythonw.exe")
    runner = pythonw if os.path.exists(pythonw) else sys.executable
    return runner, f'"{main_script}"'


def get_startup_shortcut_path() -> str:
    """Return full path to the shortcut in the current user's Windows Startup folder."""
    appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    startup_dir = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    os.makedirs(startup_dir, exist_ok=True)
    return os.path.join(startup_dir, SHORTCUT_NAME)


def is_startup_enabled() -> bool:
    """Check whether the Startup shortcut currently exists."""
    return os.path.exists(get_startup_shortcut_path())


def set_startup_enabled(enabled: bool) -> None:
    """Create or remove the Windows Startup shortcut."""
    shortcut_path = get_startup_shortcut_path()

    if not enabled:
        if os.path.exists(shortcut_path):
            try:
                os.remove(shortcut_path)
            except OSError:
                pass
        return

    target_path, arguments = get_launch_target()
    working_dir = get_app_dir()

    ps_shortcut = shortcut_path.replace("'", "''")
    ps_target = target_path.replace("'", "''")
    ps_args = arguments.replace("'", "''")
    ps_workdir = working_dir.replace("'", "''")

    ps_script = (
        "$WshShell = New-Object -ComObject WScript.Shell; "
        f"$Shortcut = $WshShell.CreateShortcut('{ps_shortcut}'); "
        f"$Shortcut.TargetPath = '{ps_target}'; "
        f"$Shortcut.Arguments = '{ps_args}'; "
        f"$Shortcut.WorkingDirectory = '{ps_workdir}'; "
        "$Shortcut.Save()"
    )

    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=15,
    )


def get_installed_printers() -> list[str]:
    """Return installed Windows printer names, always starting with 'Default Printer'."""
    options = [DEFAULT_PRINTER_OPTION]
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Printer | Select-Object -ExpandProperty Name",
            ],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                name = line.strip()
                if name and name not in options:
                    options.append(name)
    except Exception:
        pass
    return options


def quit_and_clear_config(parent=None) -> None:
    """Clear config.json and immediately exit the entire process."""
    try:
        clear_saved_config()
    except Exception as exc:
        messagebox.showerror("Error", f"Could not clear config.json:\n{exc}", parent=parent)
    try:
        if parent is not None:
            parent.quit()
            parent.destroy()
    finally:
        os._exit(0)


def show_running_window(show_event=None) -> None:
    """Display the running status window; re-open it if closed and signaled again."""
    ctrl = tk.Tk()
    ctrl.withdraw()  # Keep an invisible Tk root alive so .after() keeps polling after 'X'

    state = {"win": None}

    def open_or_focus_win():
        win = state["win"]
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            try:
                win.attributes("-topmost", True)
                win.focus_force()
                win.attributes("-topmost", False)
            except tk.TclError:
                pass
            return

        new_win = tk.Toplevel(ctrl)
        new_win.title("Remote Printer Setup")
        new_win.geometry("360x160")
        new_win.resizable(False, False)

        def on_close():
            state["win"] = None
            new_win.destroy()

        new_win.protocol("WM_DELETE_WINDOW", on_close)

        tk.Label(new_win, text="Application is running", font=("TkDefaultFont", 12)).pack(pady=(28, 16))
        tk.Button(
            new_win,
            text="Quit & Clear Config",
            command=lambda: quit_and_clear_config(new_win),
            width=20,
        ).pack()

        state["win"] = new_win
        new_win.lift()
        new_win.focus_force()

    def poll_show_signal():
        if is_show_window_signaled(show_event):
            open_or_focus_win()
        ctrl.after(150, poll_show_signal)

    # Show immediately on startup
    open_or_focus_win()

    if show_event:
        ctrl.after(150, poll_show_signal)

    ctrl.mainloop()


def load_or_prompt_config() -> dict:
    """
    If config values are already set, return them immediately so the bot can start.
    If not set, show the setup form without 'Quit & Clear Config'.
    """
    config_path = get_config_path()
    existing = {}

    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    if "run_on_startup" in existing:
        try:
            set_startup_enabled(bool(existing["run_on_startup"]))
        except Exception:
            pass

    if existing.get("bot_token") and existing.get("admin_id"):
        return existing

    saved_config = {}
    printer_choices = get_installed_printers()

    root = tk.Tk()
    root.title("Remote Printer Setup")
    root.geometry("440x335")
    root.resizable(False, False)

    # 1. Telegram Bot Token
    tk.Label(root, text="Telegram Bot Token:", anchor="w").pack(fill="x", padx=18, pady=(14, 3))
    token_entry = tk.Entry(root, width=52, show="*")
    token_entry.pack(padx=18)
    if existing.get("bot_token"):
        token_entry.insert(0, existing["bot_token"])

    # 2. Admin Telegram ID
    tk.Label(root, text="Admin Telegram User ID (numbers only):", anchor="w").pack(fill="x", padx=18, pady=(10, 3))
    admin_entry = tk.Entry(root, width=52)
    admin_entry.pack(padx=18)
    if existing.get("admin_id"):
        admin_entry.insert(0, str(existing["admin_id"]))

    # 3. Optional Printer Dropdown
    tk.Label(root, text="Target Printer (optional):", anchor="w").pack(fill="x", padx=18, pady=(10, 3))
    saved_printer = existing.get("printer_name") or DEFAULT_PRINTER_OPTION
    if saved_printer not in printer_choices:
        printer_choices.append(saved_printer)

    printer_var = tk.StringVar(value=saved_printer)
    printer_dropdown = ttk.Combobox(
        root,
        textvariable=printer_var,
        values=printer_choices,
        state="readonly",
        width=49,
    )
    printer_dropdown.pack(padx=18)

    # 4. Startup Checkbox
    startup_var = tk.BooleanVar(value=bool(existing.get("run_on_startup", is_startup_enabled())))
    tk.Checkbutton(
        root,
        text="Run automatically when I sign in to Windows",
        variable=startup_var,
        anchor="w",
    ).pack(fill="x", padx=18, pady=(12, 4))

    def on_save():
        token = token_entry.get().strip()
        raw_admin = admin_entry.get().strip()

        if not token:
            messagebox.showwarning("Missing Token", "Please enter your Telegram bot token.", parent=root)
            return

        try:
            admin_id = int(raw_admin)
        except ValueError:
            messagebox.showwarning("Invalid ID", "Admin Telegram ID must be a number.", parent=root)
            return

        selected_printer = printer_var.get().strip()
        printer_name = "" if (not selected_printer or selected_printer == DEFAULT_PRINTER_OPTION) else selected_printer
        run_startup = bool(startup_var.get())

        try:
            set_startup_enabled(run_startup)
        except Exception as exc:
            messagebox.showwarning(
                "Startup Shortcut Warning",
                f"Could not update Windows Startup shortcut:\n{exc}",
                parent=root,
            )

        payload = {
            "bot_token": token,
            "admin_id": admin_id,
            "printer_name": printer_name,
            "run_on_startup": run_startup,
            "allowed_users": existing.get("allowed_users", [admin_id]),
        }

        save_config(payload)
        saved_config.update(payload)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", root.destroy)

    btn_frame = tk.Frame(root)
    btn_frame.pack(pady=14)
    tk.Button(btn_frame, text="Save & Start Bot", command=on_save, width=20).pack()

    root.mainloop()

    if not saved_config.get("bot_token") or not saved_config.get("admin_id"):
        raise SystemExit("Setup was closed before saving configuration.")

    return saved_config


def load_latest_config() -> dict:
    """Reload config.json from disk so runtime user changes stay current."""
    config_path = get_config_path()
    data = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}

    admin_id = data.get("admin_id")
    raw_users = data.get("allowed_users", [])
    users = []
    for uid in raw_users:
        try:
            uid_int = int(uid)
            if uid_int not in users:
                users.append(uid_int)
        except (TypeError, ValueError):
            pass

    if admin_id is not None:
        try:
            admin_int = int(admin_id)
            if admin_int not in users:
                users.insert(0, admin_int)
            data["admin_id"] = admin_int
        except (TypeError, ValueError):
            pass

    data["allowed_users"] = users
    data.setdefault("printer_name", "")
    return data


def save_config(cfg: dict) -> None:
    """Persist updated configuration to config.json."""
    config_path = get_config_path()
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def add_allowed_user(user_id: int) -> list[int]:
    """Add a Telegram user ID to allowed_users and save config.json."""
    cfg = load_latest_config()
    users = cfg["allowed_users"]
    if user_id not in users:
        users.append(user_id)
        cfg["allowed_users"] = users
        save_config(cfg)
    return cfg["allowed_users"]


def remove_allowed_user(user_id: int) -> tuple[bool, list[int]]:
    """Remove a user ID (admin cannot be removed) and save config.json."""
    cfg = load_latest_config()
    admin_id = cfg.get("admin_id")
    if admin_id is not None and user_id == admin_id:
        return False, cfg["allowed_users"]

    users = cfg["allowed_users"]
    if user_id in users:
        users.remove(user_id)
        cfg["allowed_users"] = users
        save_config(cfg)
        return True, cfg["allowed_users"]
    return False, users


def set_printer_name(printer_name: str) -> str:
    """Save a target printer name (or '' for default printer) to config.json."""
    cfg = load_latest_config()
    cleaned = "" if not printer_name or printer_name.strip().lower() == "default" else printer_name.strip()
    cfg["printer_name"] = cleaned
    save_config(cfg)
    return cleaned