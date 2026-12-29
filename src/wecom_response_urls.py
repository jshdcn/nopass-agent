"""企业微信 URL 回调 response_url 的本地存储。

response_url 只在下发回调的那次报文里出现，过期时间由平台控制；这里按
chat_id 落盘，跨进程（连接器与 deliver）复用。文件读写加锁并原子替换。
"""
import contextlib
import fcntl
import json
import os
import threading
import time

DEFAULT_PATH = "/var/lib/nopass-agent/wecom-response-urls.json"
RESPONSE_URL_TTL = 24 * 60 * 60


def path():
    return os.environ.get("WECOM_RESPONSE_URLS_FILE", "").strip() or DEFAULT_PATH


class ResponseUrls:
    def __init__(self, file_path=None):
        self._file_path = file_path
        self._thread_lock = threading.Lock()

    @property
    def path(self):
        return self._file_path or path()

    @property
    def lock_path(self):
        return self.path + ".lock"

    @contextlib.contextmanager
    def _locked(self):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        lock_dir = os.path.dirname(self.lock_path)
        if lock_dir:
            os.makedirs(lock_dir, exist_ok=True)
        with self._thread_lock:
            with open(self.lock_path, "a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        tmp = f"{self.path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def put(self, chat_id, url):
        if not (chat_id and url):
            return
        with self._locked():
            data = self._load()
            data[str(chat_id)] = {
                "url": str(url),
                "expires_at": time.time() + RESPONSE_URL_TTL,
            }
            self._save(data)

    def get(self, chat_id):
        if not chat_id:
            return ""
        try:
            with self._locked():
                data = self._load()
                item = data.get(str(chat_id))
                if not isinstance(item, dict):
                    return ""
                if time.time() >= float(item.get("expires_at") or 0):
                    data.pop(str(chat_id), None)
                    self._save(data)
                    return ""
                return str(item.get("url") or "")
        except OSError:
            return ""


_default = ResponseUrls()


def put_response_url(chat_id, url):
    return _default.put(chat_id, url)


def get_response_url(chat_id):
    return _default.get(chat_id)