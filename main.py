import ctypes
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import requests
from PIL import Image, ImageOps

from config_ui import (
    add_allowed_user,
    create_show_window_event,
    get_app_dir,
    load_latest_config,
    load_or_prompt_config,
    remove_allowed_user,
    set_printer_name,
    show_running_window,
    signal_show_window_event,
)

SINGLE_INSTANCE_MUTEX_NAME = "Global\\TelegramRemotePrinterBot_SingleInstance_v1"


def acquire_single_instance_lock():
    """Return the Windows mutex handle if this is the first instance, or None if already running."""
    if os.name != "nt":
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
    last_error = ctypes.get_last_error()

    # ERROR_ALREADY_EXISTS == 183
    if not handle or last_error == 183:
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


ALLOWED = (".pdf", ".jpg", ".jpeg", ".png")
MAX_BYTES = 20 * 1024 * 1024  # Telegram bot download limit


def get_bundled_path(relative_path: str) -> str:
    """Return path inside the PyInstaller .exe bundle, or local folder during dev."""
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def setup_logging() -> str:
    """Save logs next to the .exe since --noconsole hides terminal output."""
    log_path = os.path.join(get_app_dir(), "printer_bot.log")
    logging.basicConfig(
        filename=log_path,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )
    return log_path


def list_windows_printers() -> list[str]:
    """Return installed Windows printer names."""
    printers = []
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
                if name and name not in printers:
                    printers.append(name)
    except Exception:
        pass
    return printers


def run_bot(bot_token: str, admin_id: int, sumatra_path: str, printer_name: str = ""):
    api_url = f"https://api.telegram.org/bot{bot_token}"
    file_api_url = f"https://api.telegram.org/file/bot{bot_token}"

    def send_to(chat_id: int, text: str):
        try:
            requests.post(
                f"{api_url}/sendMessage",
                data={"chat_id": chat_id, "text": text},
                timeout=15,
            )
        except requests.RequestException:
            pass

    def download(file_id: str, folder: str, name: str) -> str:
        info = requests.get(
            f"{api_url}/getFile",
            params={"file_id": file_id},
            timeout=30,
        ).json()
        if not info.get("ok"):
            raise RuntimeError("Could not get file (maybe over 20 MB)")
        path = os.path.join(folder, name)
        data = requests.get(
            f"{file_api_url}/{info['result']['file_path']}",
            timeout=120,
        )
        with open(path, "wb") as f:
            f.write(data.content)
        return path

    def to_pdf(path: str) -> str:
        if path.lower().endswith(".pdf"):
            return path

        # A4 size in points (1 inch = 72 points): 210mm x 297mm -> ~595 x 842 pt
        page_w_pt, page_h_pt = 595.28, 841.89
        margin_pt = 24.0  # ~8.5 mm margin on all sides

        with Image.open(path) as raw_img:
            # Respect camera/phone EXIF rotation so portrait/landscape photos don't flip
            img = ImageOps.exif_transpose(raw_img).convert("RGB")
            img_w, img_h = img.size

            avail_w = max(1.0, page_w_pt - 2 * margin_pt)
            avail_h = max(1.0, page_h_pt - 2 * margin_pt)

            # Fit image inside margins while preserving aspect ratio
            scale = min(avail_w / img_w, avail_h / img_h)
            target_w_pt = img_w * scale
            target_h_pt = img_h * scale

            # Render at 200 DPI onto an A4 canvas so margins and aspect ratio stay exact
            canvas_w_px = int(round(page_w_pt / 72.0 * 200))
            canvas_h_px = int(round(page_h_pt / 72.0 * 200))
            paste_w_px = max(1, int(round(target_w_pt / 72.0 * 200)))
            paste_h_px = max(1, int(round(target_h_pt / 72.0 * 200)))
            offset_x = (canvas_w_px - paste_w_px) // 2
            offset_y = (canvas_h_px - paste_h_px) // 2

            resized = img.resize((paste_w_px, paste_h_px), Image.Resampling.LANCZOS)
            page = Image.new("RGB", (canvas_w_px, canvas_h_px), (255, 255, 255))
            page.paste(resized, (offset_x, offset_y))

            pdf_path = os.path.splitext(path)[0] + ".pdf"
            page.save(pdf_path, "PDF", resolution=200.0)

        return pdf_path

    def print_pdf(pdf_path: str):
        active_printer = load_latest_config().get("printer_name", "")
        if active_printer:
            args = [
                sumatra_path,
                "-print-to",
                active_printer,
                "-print-settings",
                "fit",
                "-silent",
                pdf_path,
            ]
        else:
            args = [
                sumatra_path,
                "-print-to-default",
                "-print-settings",
                "fit",
                "-silent",
                pdf_path,
            ]
        subprocess.run(args, check=True, timeout=120)

    def delete_files(*paths):
        for p in paths:
            if not p:
                continue
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

    def handle_admin_command(chat_id: int, text: str) -> bool:
        parts = text.strip().split()
        if not parts:
            return False
        cmd = parts[0].lower()

        if cmd == "/users":
            cfg = load_latest_config()
            users = cfg["allowed_users"]
            lines = [f"Admin: {admin_id}", "Allowed users:"] + [f"- {u}" for u in users]
            send_to(chat_id, "\n".join(lines))
            return True

        if cmd == "/allow":
            if len(parts) < 2:
                send_to(chat_id, "Usage: /allow <telegram_user_id>")
                return True
            try:
                target_id = int(parts[1])
            except ValueError:
                send_to(chat_id, "User ID must be a number.")
                return True
            users = add_allowed_user(target_id)
            logging.info("Admin %s allowed user %s", admin_id, target_id)
            send_to(chat_id, f"Allowed user {target_id}. Total allowed: {len(users)}")
            return True

        if cmd == "/revoke":
            if len(parts) < 2:
                send_to(chat_id, "Usage: /revoke <telegram_user_id>")
                return True
            try:
                target_id = int(parts[1])
            except ValueError:
                send_to(chat_id, "User ID must be a number.")
                return True
            removed, _ = remove_allowed_user(target_id)
            if target_id == admin_id:
                send_to(chat_id, "Admin ID cannot be revoked.")
            elif removed:
                logging.info("Admin %s revoked user %s", admin_id, target_id)
                send_to(chat_id, f"Revoked access for user {target_id}.")
            else:
                send_to(chat_id, f"User {target_id} was not in allowed list.")
            return True

        if cmd == "/printers":
            cfg = load_latest_config()
            current = cfg.get("printer_name") or "Default Printer"
            installed = list_windows_printers()
            lines = [f"Current printer: {current}", "Available printers:"]
            if installed:
                lines.extend(f"- {p}" for p in installed)
            else:
                lines.append("- (Could not list printers; use /printer <exact name> or /printer default)")
            lines.append("Change with: /printer <exact name> or /printer default")
            send_to(chat_id, "\n".join(lines))
            return True

        if cmd == "/printer":
            raw_arg = text.strip()[len("/printer"):].strip()
            if not raw_arg:
                send_to(chat_id, "Usage: /printer <exact printer name> or /printer default")
                return True
            saved_name = set_printer_name(raw_arg)
            logging.info("Admin %s set target printer to %s", admin_id, saved_name or "DEFAULT")
            send_to(chat_id, f"Active printer set to: {saved_name or 'Default Printer'}")
            return True

        return False

    def handle(msg: dict):
        sender = msg.get("from", {})
        user_id = sender.get("id")
        chat_id = msg.get("chat", {}).get("id", user_id)
        if not user_id or not chat_id:
            return

        cfg = load_latest_config()
        allowed_users = cfg["allowed_users"]
        text = (msg.get("text") or "").strip()

        if user_id == admin_id and text.startswith("/"):
            if handle_admin_command(chat_id, text):
                return

        if user_id not in allowed_users:
            send_to(
                chat_id,
                f"Access denied. Ask admin to run:\n/allow {user_id}",
            )
            return

        doc = msg.get("document")
        photo = msg.get("photo")

        if doc:
            name = doc.get("file_name", "file.pdf")
            if not name.lower().endswith(ALLOWED):
                send_to(chat_id, "Only PDF, JPG, PNG supported.")
                return
            file_id = doc["file_id"]
            size = doc.get("file_size", 0)
        elif photo:
            best = photo[-1]
            file_id = best["file_id"]
            name = "photo.jpg"
            size = best.get("file_size", 0)
        else:
            if user_id == admin_id:
                send_to(
                    chat_id,
                    "Send a PDF, JPG, or PNG file to print.\n\n"
                    "Admin Commands:\n"
                    "/printers — list available printers and active target\n"
                    "/printer <name> or /printer default — switch target printer\n"
                    "/allow <id> — grant print access to a Telegram user ID\n"
                    "/revoke <id> — remove a user's print access\n"
                    "/users — list allowed user IDs",
                )
            else:
                send_to(chat_id, "Send a PDF or image as a file to print.")
            return

        if size > MAX_BYTES:
            send_to(chat_id, "File too large (max 20 MB).")
            return

        with tempfile.TemporaryDirectory() as tmp:
            saved = pdf = None
            try:
                send_to(chat_id, "Printing...")
                saved = download(file_id, tmp, name)
                pdf = to_pdf(saved)
                print_pdf(pdf)
                logging.info("Printed %s requested by user %s", name, user_id)
                send_to(chat_id, "Printed. File deleted.")
            except Exception as e:
                logging.exception("Print job failed for user %s", user_id)
                send_to(chat_id, f"Failed: {e}")
            finally:
                delete_files(saved, pdf)

    offset = None
    old = requests.get(
        f"{api_url}/getUpdates",
        params={"offset": -1},
        timeout=30,
    ).json()
    if old.get("result"):
        offset = old["result"][-1]["update_id"] + 1

    logging.info(
        "Bot online for admin_id=%s | printer=%s | sumatra=%s",
        admin_id,
        printer_name or "DEFAULT",
        sumatra_path,
    )
    send_to(admin_id, "Printer online.")

    while True:
        try:
            r = requests.get(
                f"{api_url}/getUpdates",
                params={"timeout": 30, "offset": offset},
                timeout=40,
            ).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                if "message" in upd:
                    handle(upd["message"])
        except requests.RequestException:
            time.sleep(5)


def main():
    setup_logging()
    lock_handle = acquire_single_instance_lock()
    if not lock_handle:
        logging.info("Another instance is running; signaling it to show status window.")
        signal_show_window_event()
        return

    show_event = create_show_window_event()

    try:
        config = load_or_prompt_config()
        sumatra_exe = get_bundled_path(os.path.join("bin", "SumatraPDF.exe"))

        if not os.path.exists(sumatra_exe):
            raise FileNotFoundError(f"SumatraPDF.exe not found at: {sumatra_exe}")

        threading.Thread(target=show_running_window, args=(show_event,), daemon=True).start()

        run_bot(
            bot_token=config["bot_token"],
            admin_id=config["admin_id"],
            sumatra_path=sumatra_exe,
            printer_name=config.get("printer_name", ""),
        )
    except SystemExit:
        raise
    except Exception:
        logging.exception("Fatal error while running RemotePrinter")
        raise


if __name__ == "__main__":
    main()