from __future__ import annotations

import ftplib
import os
import socket
import sys
import time
from pathlib import Path

LOCAL_PATH = Path(os.getenv("LOCAL_IMAGE_PATH", "output/wetter.png"))
MAX_ATTEMPTS = int(os.getenv("FTP_RETRIES", "4"))
CONNECT_TIMEOUT = int(os.getenv("FTP_TIMEOUT", "15"))


def parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def resolve_ipv4(host: str, port: int) -> str:
    """Erzwingt IPv4, da GitHub-Actions-Runner kein ausgehendes IPv6 routen."""
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if infos:
        return infos[0][4][0]
    return host


def _store_atomic(ftp: ftplib.FTP, local_path: Path, remote_filename: str) -> None:
    tmp_filename = f".{remote_filename}.tmp"
    with local_path.open("rb") as fh:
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
            with local_path.open("rb") as fh:
                ftp.storbinary(f"STOR {remote_filename}", fh)


def upload_once(
    host: str,
    port: int,
    user: str,
    password: str,
    remote_dir: str,
    files: list[tuple[Path, str]],
    use_tls: bool,
) -> None:
    connect_host = resolve_ipv4(host, port)
    ftp: ftplib.FTP = ftplib.FTP_TLS() if use_tls else ftplib.FTP()
    ftp.connect(host=connect_host, port=port, timeout=CONNECT_TIMEOUT)
    # Original-Hostname für TLS-Zertifikatsprüfung / SNI beibehalten
    ftp.host = host
    try:
        ftp.login(user=user, passwd=password)
        if isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()

        if remote_dir and remote_dir != ".":
            ftp.cwd(remote_dir)

        for local_path, remote_filename in files:
            _store_atomic(ftp, local_path, remote_filename)
            print(
                f"Hochgeladen: {local_path} -> {host} ({connect_host}):{port}"
                f"{remote_dir.rstrip('/')}/{remote_filename} (TLS={'an' if use_tls else 'aus'})"
            )
    finally:
        try:
            ftp.quit()
        except ftplib.all_errors:
            ftp.close()


def parse_extra_files(raw: str | None) -> list[tuple[Path, str]]:
    """Parst optionale Zusatzdateien im Format 'local/path:remote_name,...' (nur existierende)."""
    extras: list[tuple[Path, str]] = []
    if not raw:
        return extras
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            local_s, remote_s = item.split(":", 1)
            local_p = Path(local_s.strip())
            remote_n = remote_s.strip()
        else:
            local_p = Path(item)
            remote_n = local_p.name
        if local_p.is_file() and remote_n:
            extras.append((local_p, remote_n))
    return extras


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

    files_to_upload: list[tuple[Path, str]] = [(LOCAL_PATH, remote_filename)]
    files_to_upload.extend(parse_extra_files(os.getenv("FTP_EXTRA_FILES")))

    retryable_errors = (OSError, *ftplib.all_errors)
    last_err: Exception | None = None
    for attempt in range(1, max(1, MAX_ATTEMPTS) + 1):
        try:
            upload_once(host, port, user, password, remote_dir, files_to_upload, use_tls)
            return
        except retryable_errors as exc:
            last_err = exc
            if attempt < MAX_ATTEMPTS:
                wait_s = attempt * 4
                print(
                    f"FTP-Versuch {attempt}/{MAX_ATTEMPTS} fehlgeschlagen ({type(exc).__name__}: {exc}) – "
                    f"warte {wait_s}s...",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
    assert last_err is not None
    raise last_err


if __name__ == "__main__":
    upload_file()
