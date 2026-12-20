from __future__ import annotations

import ftplib
import os
from pathlib import Path

LOCAL_PATH = Path(os.getenv("LOCAL_IMAGE_PATH", "output/wetter.png"))


def parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def upload_file() -> None:
    if not LOCAL_PATH.is_file():
        raise FileNotFoundError(f"Bilddatei nicht gefunden: {LOCAL_PATH}")

    host = os.environ["FTP_HOST"]
    port = int(os.getenv("FTP_PORT") or "21")
    user = os.environ["FTP_USER"]
    password = os.environ["FTP_PASS"]
    remote_dir = (os.getenv("FTP_DIR") or "/").strip()
    remote_filename = (os.getenv("FTP_FILENAME") or "wetter.png").strip()
    use_tls = parse_bool(os.getenv("FTP_USE_TLS"), default=True)

    ftp: ftplib.FTP = ftplib.FTP_TLS() if use_tls else ftplib.FTP()
    ftp.connect(host=host, port=port, timeout=30)
    try:
        ftp.login(user=user, passwd=password)
        if isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()

        if remote_dir and remote_dir != ".":
            ftp.cwd(remote_dir)

        tmp_filename = f".{remote_filename}.tmp"
        with LOCAL_PATH.open("rb") as fh:
            ftp.storbinary(f"STOR {tmp_filename}", fh)

        try:
            ftp.rename(tmp_filename, remote_filename)
        except ftplib.error_perm:
            # Manche FTP-Server erlauben kein Überschreiben per RENAME.
            try:
                ftp.delete(remote_filename)
                ftp.rename(tmp_filename, remote_filename)
            except ftplib.error_perm:
                try:
                    ftp.delete(tmp_filename)
                except ftplib.all_errors:
                    pass
                with LOCAL_PATH.open("rb") as fh:
                    ftp.storbinary(f"STOR {remote_filename}", fh)

        print(
            f"Hochgeladen: {LOCAL_PATH} -> {host}:{port}{remote_dir.rstrip('/')}/{remote_filename} "
            f"(TLS={'an' if use_tls else 'aus'})"
        )
    finally:
        try:
            ftp.quit()
        except ftplib.all_errors:
            ftp.close()


if __name__ == "__main__":
    upload_file()
