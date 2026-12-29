"""
SQLite 一致性快照、本地认证加密（Scrypt + AES-256-GCM）及 Google Drive 备份/恢复（V2.3）
- 仅上传密文到云端，密钥严禁写入仓库或上传至云盘。
- 恢复时严格校验格式版本、数据库 SHA-256 与 SQLite integrity_check。
- 本地库与备份存在差异时保留双份，绝不静默覆盖。
"""
import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from typing import Dict, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt


MAGIC = b"SUIBKP01"
FORMAT_VERSION = 1
SALT_LEN = 16
NONCE_LEN = 12
KEY_ENV_VAR = "SUI_BACKUP_KEY"
DEFAULT_KEY_PATH = os.path.join("data", "backup.key")
DEFAULT_GDRIVE_FOLDER = "SuiAccountingBackups"


def _now_tag() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    return kdf.derive(passphrase.encode("utf-8"))


def ensure_backup_key(key_path: Optional[str] = DEFAULT_KEY_PATH, *, create_if_missing: bool = True) -> str:
    """获取加密密钥：优先显式 key_path（若存在），其次环境变量 SUI_BACKUP_KEY，最后自动生成随机密钥落盘。"""
    if key_path and os.path.isfile(key_path):
        with open(key_path, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if not key:
            raise ValueError(f"密钥文件为空: {key_path}")
        return key

    env_key = (os.environ.get(KEY_ENV_VAR) or "").strip()
    if env_key:
        return env_key

    if not create_if_missing:
        raise FileNotFoundError(
            f"未找到备份密钥文件 {key_path}，且未设置环境变量 {KEY_ENV_VAR}"
        )

    target = key_path or DEFAULT_KEY_PATH
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    generated = secrets.token_urlsafe(32)
    with open(target, "w", encoding="utf-8") as f:
        f.write(generated + "\n")
    return generated


def _snapshot_sqlite(src_db_path: str, dst_db_path: str) -> Dict[str, int]:
    """使用 SQLite Backup API 生成一致性快照并执行完整性检查，返回非敏感表统计。"""
    if not os.path.isfile(src_db_path):
        raise FileNotFoundError(f"数据库文件不存在: {src_db_path}")
    src = sqlite3.connect(src_db_path)
    dst = sqlite3.connect(dst_db_path)
    try:
        src.backup(dst)
        chk = dst.execute("PRAGMA integrity_check").fetchone()
        if not chk or chk[0] != "ok":
            raise RuntimeError(f"SQLite 快照完整性检查失败: {chk}")
        counts = _collect_counts(dst)
    finally:
        dst.close()
        src.close()
    return counts


def _collect_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    def _cnt(sql: str) -> int:
        try:
            return int(conn.execute(sql).fetchone()[0])
        except sqlite3.OperationalError:
            return 0

    return {
        "source_files": _cnt("SELECT COUNT(*) FROM source_files"),
        "business_events": _cnt("SELECT COUNT(*) FROM business_events"),
        "ledger_entries": _cnt("SELECT COUNT(*) FROM ledger_entries"),
        "match_groups": _cnt("SELECT COUNT(*) FROM match_groups"),
        "import_batches": _cnt("SELECT COUNT(*) FROM import_batches"),
        "verified_batches": _cnt("SELECT COUNT(*) FROM import_batches WHERE status='VERIFIED'"),
        "review_decisions": _cnt("SELECT COUNT(*) FROM review_decisions"),
        "learned_rules": _cnt("SELECT COUNT(*) FROM learned_rules"),
    }


def _run_gdrive(args: list[str]) -> str:
    cmd = ["gdrive", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gdrive 命令失败 ({' '.join(args[:3])}): {msg}")
    return proc.stdout.strip()


def _find_or_create_gdrive_folder(folder_name: str) -> str:
    out = _run_gdrive(["readonly", "search", "--name-exact", folder_name, "--type", "folder", "--json"])
    items = json.loads(out) if out else []
    for it in items:
        if it.get("name") == folder_name and not it.get("trashed", False):
            return it["id"]
    created = _run_gdrive(["mutate", "mkdir", folder_name, "--json"])
    if created:
        try:
            obj = json.loads(created)
            if isinstance(obj, dict) and obj.get("id"):
                return obj["id"]
        except json.JSONDecodeError:
            pass
    # 若 mkdir 未返回 JSON，再查一次
    out2 = _run_gdrive(["readonly", "search", "--name-exact", folder_name, "--type", "folder", "--json"])
    items2 = json.loads(out2) if out2 else []
    for it in items2:
        if it.get("name") == folder_name and not it.get("trashed", False):
            return it["id"]
    raise RuntimeError(f"创建或定位 Google Drive 目录失败: {folder_name}")


def create_encrypted_backup(
    db_path: str,
    out_dir: str = os.path.join("data", "backups"),
    key_path: Optional[str] = DEFAULT_KEY_PATH,
    *,
    upload_gdrive: bool = False,
    gdrive_folder: str = DEFAULT_GDRIVE_FOLDER,
) -> dict:
    """生成一致性 SQLite 快照并本地加密为独立版本 .enc 文件，可选上传至 Google Drive。"""
    passphrase = ensure_backup_key(key_path, create_if_missing=True)
    os.makedirs(out_dir, exist_ok=True)
    tag = _now_tag()
    enc_path = os.path.join(out_dir, f"sui_ledger_{tag}.enc")

    with tempfile.TemporaryDirectory() as tmp:
        snap_db = os.path.join(tmp, "sui_ledger.db")
        counts = _snapshot_sqlite(db_path, snap_db)
        db_sha = _sha256_file(snap_db)
        manifest = {
            "format_version": FORMAT_VERSION,
            "created_at": _now_iso(),
            "db_sha256": db_sha,
            "counts": counts,
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            ti_m = tarfile.TarInfo("manifest.json")
            ti_m.size = len(manifest_bytes)
            tf.addfile(ti_m, io.BytesIO(manifest_bytes))
            tf.add(snap_db, arcname="sui_ledger.db")
        plaintext = buf.getvalue()

    salt = secrets.token_bytes(SALT_LEN)
    nonce = secrets.token_bytes(NONCE_LEN)
    aes_key = _derive_key(passphrase, salt)
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext, MAGIC)
    blob = MAGIC + salt + nonce + ciphertext

    with open(enc_path, "wb") as f:
        f.write(blob)

    result = {
        "enc_path": enc_path,
        "enc_size_bytes": len(blob),
        "db_sha256": db_sha,
        "counts": counts,
        "uploaded": False,
        "gdrive_folder": gdrive_folder if upload_gdrive else None,
        "gdrive_file_id": None,
        "upload_error": None,
    }

    if upload_gdrive:
        try:
            folder_id = _find_or_create_gdrive_folder(gdrive_folder)
            up_out = _run_gdrive(["mutate", "upload", enc_path, "--parent", folder_id, "--json"])
            if up_out:
                try:
                    up_obj = json.loads(up_out)
                    if isinstance(up_obj, dict):
                        result["gdrive_file_id"] = up_obj.get("id")
                except json.JSONDecodeError:
                    pass
            result["uploaded"] = True
        except Exception as exc:
            result["uploaded"] = False
            result["upload_error"] = str(exc)

    return result


def download_from_gdrive(
    out_dir: str = os.path.join("data", "backups"),
    gdrive_folder: str = DEFAULT_GDRIVE_FOLDER,
    file_id: Optional[str] = None,
) -> str:
    """从 Google Drive 下载最新（或指定 ID）加密快照到本地目录。"""
    os.makedirs(out_dir, exist_ok=True)
    if file_id:
        local_path = os.path.join(out_dir, f"downloaded_{file_id}.enc")
        _run_gdrive(["readonly", "download", file_id, "--out", local_path])
        return local_path

    folder_out = _run_gdrive(["readonly", "search", "--name-exact", gdrive_folder, "--type", "folder", "--json"])
    folders = json.loads(folder_out) if folder_out else []
    folder_id = next((it["id"] for it in folders if it.get("name") == gdrive_folder and not it.get("trashed", False)), None)
    if not folder_id:
        raise FileNotFoundError(f"Google Drive 中未找到备份目录: {gdrive_folder}")

    list_out = _run_gdrive(["readonly", "ls", folder_id, "--json"])
    files = json.loads(list_out) if list_out else []
    enc_files = [
        f for f in files
        if not f.get("trashed", False) and (f.get("name") or "").endswith(".enc")
    ]
    if not enc_files:
        raise FileNotFoundError(f"Google Drive 目录 {gdrive_folder} 中没有 .enc 备份文件")
    enc_files.sort(key=lambda x: (x.get("modifiedTime") or "", x.get("name") or ""), reverse=True)
    latest = enc_files[0]
    local_path = os.path.join(out_dir, latest["name"])
    _run_gdrive(["readonly", "download", latest["id"], "--out", local_path])
    return local_path


def restore_encrypted_backup(
    enc_path: str,
    target_db_path: str,
    key_path: Optional[str] = DEFAULT_KEY_PATH,
) -> dict:
    """
    解密并校验备份快照后恢复到 target_db_path。
    冲突保护：若目标已存在且内容与备份不同，保留两份（另存 .restored_<ts>.db），禁止覆盖。
    """
    if not os.path.isfile(enc_path):
        raise FileNotFoundError(f"备份文件不存在: {enc_path}")
    passphrase = ensure_backup_key(key_path, create_if_missing=False)

    with open(enc_path, "rb") as f:
        blob = f.read()
    header_len = len(MAGIC) + SALT_LEN + NONCE_LEN
    if len(blob) <= header_len or blob[:len(MAGIC)] != MAGIC:
        raise ValueError("备份文件格式无效或魔数不匹配")

    salt = blob[len(MAGIC):len(MAGIC) + SALT_LEN]
    nonce = blob[len(MAGIC) + SALT_LEN:header_len]
    ciphertext = blob[header_len:]
    aes_key = _derive_key(passphrase, salt)
    try:
        plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, MAGIC)
    except Exception as exc:
        raise ValueError("备份解密失败：密钥错误或密文已损坏") from exc

    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tf:
            if sys.version_info >= (3, 12):
                tf.extractall(tmp, filter="data")
            else:
                tf.extractall(tmp)
        manifest_path = os.path.join(tmp, "manifest.json")
        extracted_db = os.path.join(tmp, "sui_ledger.db")
        if not os.path.isfile(manifest_path) or not os.path.isfile(extracted_db):
            raise ValueError("备份包内容不完整（缺少 manifest.json 或 sui_ledger.db）")

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if manifest.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"不支持的备份版本: {manifest.get('format_version')}")
        actual_sha = _sha256_file(extracted_db)
        if actual_sha != manifest.get("db_sha256"):
            raise ValueError("备份数据库 SHA-256 校验失败")

        conn = sqlite3.connect(extracted_db)
        try:
            chk = conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"恢复库 integrity_check 失败: {chk}")
            restored_counts = _collect_counts(conn)
        finally:
            conn.close()

        parent = os.path.dirname(os.path.abspath(target_db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)

        if not os.path.exists(target_db_path):
            shutil.copy2(extracted_db, target_db_path)
            return {
                "status": "RESTORED",
                "target_db_path": target_db_path,
                "restored_path": target_db_path,
                "db_sha256": actual_sha,
                "counts": restored_counts,
                "manifest_created_at": manifest.get("created_at"),
            }

        # 目标已存在：先用一致性快照比较本地与备份
        local_snap = os.path.join(tmp, "local_check.db")
        local_counts = _snapshot_sqlite(target_db_path, local_snap)
        local_sha = _sha256_file(local_snap)
        if local_sha == actual_sha:
            return {
                "status": "IDENTICAL_NOOP",
                "target_db_path": target_db_path,
                "restored_path": target_db_path,
                "db_sha256": actual_sha,
                "counts": restored_counts,
                "manifest_created_at": manifest.get("created_at"),
            }

        # 双方不一致：禁止覆盖，保留双份
        base, ext = os.path.splitext(target_db_path)
        alt_path = f"{base}.restored_{_now_tag()}{ext or '.db'}"
        shutil.copy2(extracted_db, alt_path)
        return {
            "status": "CONFLICT_KEPT_BOTH",
            "target_db_path": target_db_path,
            "restored_path": alt_path,
            "db_sha256": actual_sha,
            "local_counts": local_counts,
            "counts": restored_counts,
            "manifest_created_at": manifest.get("created_at"),
        }
