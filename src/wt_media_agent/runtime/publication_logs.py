"""Task-scoped UTF-8 files under the resolved Agent log directory."""
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import RLock
import time

logger = logging.getLogger(__name__)
ID = re.compile(r'[1-9][0-9]{0,19}\Z')
ATTEMPT = re.compile(rb' \[attempt=([1-9][0-9]{0,19})\]\n')
READ_BYTES = 96 * 1024
_SENSITIVE_ASSIGN = re.compile(
    r'(?i)(?<=[\s,;|&^])?([a-z0-9_]*(?:cookie|cookies|token|authorization|password|passwd|secret|bili_jct|sessdata|bduss|stoken))\s*([=:])\s*([^\s,;]+)'
)
_SENSITIVE_BEARER = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*')
_SENSITIVE_PROXY_AUTH = re.compile(r'(?i)(https?|socks5h?)://([^:@/\s]+):([^@/\s]+)@')
_SENSITIVE_KV_KEYS = frozenset({
    'cookie', 'cookies', 'token', 'access_token', 'refresh_token', 'authorization',
    'password', 'passwd', 'secret', 'proxy_password', 'signed_url', 'download_url',
})


def redact_log_text(value: str) -> str:
    """Strip credentials, tokens, cookies and proxy passwords from log strings."""
    cleaned = ' '.join(str(value).splitlines())
    cleaned = _SENSITIVE_PROXY_AUTH.sub(r'\1://***:***@', cleaned)
    cleaned = _SENSITIVE_BEARER.sub('Bearer ***', cleaned)
    cleaned = _SENSITIVE_ASSIGN.sub(r'\1\2***', cleaned)
    return cleaned


def _format_kv_token(key: str, value: object) -> str:
    if value is None or value == '':
        return ''
    k = str(key).strip().lower()
    if not k or any(bad in k for bad in _SENSITIVE_KV_KEYS):
        return ''
    raw = redact_log_text(str(value)).strip()
    if not raw:
        return ''
    if any(ch.isspace() for ch in raw):
        raw = raw.replace(' ', '_')
    return f'{k}={raw[:160]}'


class PublicationLogs:
    def __init__(self, directory, cloud, retention_days, *, protected=lambda user, task: False, current=lambda token: True):
        self.directory = Path(directory) / 'publication'
        self.cloud = cloud
        self.retention_seconds = retention_days * 86400
        self.protected = protected
        self.current = current
        self._io = RLock()

    def _directory(self, user):
        if not isinstance(user, str) or not ID.fullmatch(user):
            raise ValueError('invalid publication log owner')
        directory = self.directory / user
        if self.directory.is_symlink() or directory.is_symlink():
            raise OSError('invalid publication log directory')
        return directory

    def _path(self, user, task):
        if not isinstance(task, str) or not ID.fullmatch(task):
            raise ValueError('invalid publication task identifier')
        path = self._directory(user) / f'{task}.log'
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError('invalid publication log file')
        return path

    def append(
        self,
        user,
        task,
        attempt,
        message,
        *,
        label,
        level='INFO',
        event=None,
        platform=None,
        uid=None,
        profile_id=None,
        stage=None,
        code=None,
        duration_ms=None,
        http_status=None,
        platform_code=None,
        site=None,
        extra=None,
    ):
        # Callers supply fixed messages or bounded, non-secret fields; never raw exceptions.
        if level not in ('INFO', 'WARN', 'ERROR') or not isinstance(attempt, str) or not ID.fullmatch(attempt):
            return
        try:
            with self._io:
                path = self._path(user, task)
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')
                text = redact_log_text(message)[:1600]
                kv_pairs = [
                    ('src', 'agent'),
                    ('event', event),
                    ('task_id', task),
                    ('attempt_id', attempt),
                    ('platform', platform),
                    ('uid', uid),
                    ('profile_id', profile_id),
                    ('stage', stage),
                    ('code', code),
                    ('duration_ms', duration_ms),
                    ('http', http_status),
                    ('platform_code', platform_code),
                    ('site', site),
                ]
                if isinstance(extra, dict):
                    for key, val in extra.items():
                        kv_pairs.append((key, val))
                kv_text = ' '.join(tok for k, v in kv_pairs if (tok := _format_kv_token(k, v)))
                suffix = f' | {kv_text}' if kv_text else ''
                row = f'{stamp} [{level}] {label} · {text}{suffix} [attempt={attempt}]\n'.encode()
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | (getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)), 0o600), 'wb') as stream:
                    stream.write(row)
        except (OSError, ValueError):
            logger.warning('publication task log write unavailable')

    @staticmethod
    def _file_key(stat):
        return f'{stat.st_dev}:{stat.st_ino}:{getattr(stat, "st_birthtime", 0)}'

    @staticmethod
    def _modified_at(stat):
        return datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec='seconds')

    def list(self, user):
        directory = self._directory(user)
        if not directory.is_dir():
            return {'user_id': user, 'files': []}
        files = []
        for path in directory.iterdir():
            if path.suffix != '.log' or not ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            files.append({'task_id': path.stem, 'name': path.name, 'size_bytes': stat.st_size,
                          'modified_at': self._modified_at(stat)})
        return {'user_id': user, 'files': sorted(files, key=lambda file: file['modified_at'], reverse=True)}

    def read(self, user, task, offset, file_key, *, metadata=False):
        if type(offset) is not int or not 0 <= offset < 2**53 or not isinstance(file_key, str) or len(file_key) > 150:
            raise ValueError('invalid publication log cursor')
        with self._io:
            try:
                path = self._path(user, task)
                with os.fdopen(os.open(path, os.O_RDONLY | (getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))), 'rb') as stream:
                    stat = os.fstat(stream.fileno())
                    if not S_ISREG(stat.st_mode):
                        raise OSError('invalid publication log file')
                    key = self._file_key(stat)
                    reset = bool(file_key and file_key != key) or offset > stat.st_size
                    offset = 0 if reset else offset
                    stream.seek(offset)
                    raw = stream.read(READ_BYTES) if not metadata else b''
                    complete = raw.rfind(b'\n') + 1
                    return {'exists': True, 'name': path.name, 'file_key': key, 'modified_at': self._modified_at(stat),
                            'lines': raw[:complete].decode('utf-8', errors='replace').splitlines(), 'offset': offset + complete,
                            'has_more': offset + complete < stat.st_size, 'reset': reset}
            except FileNotFoundError:
                return {'exists': False, 'name': f'{task}.log', 'lines': [], 'offset': 0, 'file_key': '', 'reset': True}

    def cleanup(self, token, user, *, expired_only=False):
        result = dict(files_removed=0, freed_bytes=0, kept=[], failures=[])
        cutoff = time.time() - self.retention_seconds
        for item in self.list(user)['files']:
            if not self.current(token):
                break
            try:
                path = self._path(user, item['task_id'])
                before = path.stat()
                if expired_only and before.st_mtime >= cutoff:
                    continue
                if self.protected(user, item['task_id']):
                    result['kept'].append({'name': path.name, 'reason': '任务仍在执行或等待回报'})
                    continue
                with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
                    if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                        continue
                    stream.seek(max(before.st_size - READ_BYTES, 0))
                    attempts = ATTEMPT.findall(stream.read(READ_BYTES))
                if not attempts:
                    result['kept'].append({'name': path.name, 'reason': '状态未确认'})
                    continue
                try:
                    state = self.cloud.original_publication_attempt(token, item['task_id'], attempts[-1].decode('ascii'))
                except Exception:
                    state = {}
                if state.get('task_log_cleanup_allowed') is not True:
                    result['kept'].append({'name': path.name, 'reason': '任务在途或状态未确认'})
                    continue
                with self._io:
                    if not self.current(token) or self.protected(user, item['task_id']):
                        continue
                    after = path.stat()
                    if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
                        result['kept'].append({'name': path.name, 'reason': '文件仍在更新'})
                        continue
                    path.unlink()
                result['files_removed'] += 1
                result['freed_bytes'] += before.st_size
            except FileNotFoundError:
                continue
            except OSError:
                result['failures'].append({'path': item['name'], 'reason': '本机任务日志无法清理'})
        return result
