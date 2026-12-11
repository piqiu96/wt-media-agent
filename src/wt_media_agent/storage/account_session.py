"""Owner- and Profile-bound session snapshots in the local encrypted cache."""
from dataclasses import dataclass
import base64
import json
import secrets
import sys
from threading import Lock
import time

from sqlalchemy import delete, select, update

from wt_media_agent.runtime.constants import ALL_PLATFORMS
from wt_media_agent.storage.database import retry_write
from wt_media_agent.storage.models import AccountSessionCacheModel as CacheRow

RETENTION_NS = 30 * 24 * 60 * 60 * 10**9


class SystemSessionCipher:
    def __init__(self):
        self._lock = Lock()
        self._key = None

    def _cipher(self, *, create):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        with self._lock:
            if self._key is None:
                if sys.platform == 'darwin':
                    from keyring.backends.macOS import Keyring
                elif sys.platform == 'win32':
                    from keyring.backends.Windows import WinVaultKeyring as Keyring
                else:
                    raise RuntimeError('system credential storage unavailable')
                store = Keyring()
                service, account = 'WTMedia Agent', 'account-session-cache-v1'
                encoded = store.get_password(service, account)
                if not encoded:
                    if not create:
                        raise RuntimeError('session cache key unavailable')
                    encoded = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode('ascii')
                    store.set_password(service, account, encoded)
                self._key = base64.b64decode(encoded, validate=True)
            return AESGCM(self._key)

    def seal(self, data, scope):
        nonce = secrets.token_bytes(12)
        return nonce + self._cipher(create=True).encrypt(nonce, data, scope)

    def open(self, data, scope):
        return self._cipher(create=False).decrypt(data[:12], data[12:], scope)


@dataclass(frozen=True)
class SessionSnapshot:
    ciphertext: bytes
    cookies: list


class AccountSessionStore:
    def __init__(self, database, environment, *, cipher=None, clock=time.time_ns):
        self.database = database
        self.environment = environment
        self.cipher = cipher or SystemSessionCipher()
        self.clock = clock

    def scope(self, user, platform, account, profile):
        if (platform not in ALL_PLATFORMS or not all(isinstance(x, str) and x.isascii() and x.isdecimal()
                and 0 < len(x) <= 20 and x[0] != '0' for x in (user, account))
                or not isinstance(profile, str) or not profile or len(profile) > 255):
            raise ValueError('invalid account session scope')
        return dict(environment=self.environment, user_id=user, platform=platform,
                    media_account_id=account, bit_profile_id=profile)

    @staticmethod
    def _associated_data(scope):
        return json.dumps(scope, sort_keys=True).encode()

    @retry_write
    def save(self, scope, cookies):
        if not isinstance(cookies, list) or not cookies or not all(isinstance(cookie, dict) for cookie in cookies):
            raise ValueError('invalid session snapshot')
        raw = json.dumps(cookies, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > 1024 * 1024:
            raise ValueError('session snapshot too large')
        ciphertext = self.cipher.seal(raw, self._associated_data(scope))
        current = dict(cookie_ciphertext=ciphertext, verified_at=self.clock())
        with self.database.session.begin() as session:
            account_scope = {key: value for key, value in scope.items() if key != 'bit_profile_id'}
            session.execute(delete(CacheRow).filter_by(**account_scope).where(CacheRow.bit_profile_id != scope['bit_profile_id']))
            self.database.upsert(session, CacheRow, {**scope, **current}, current)

    def load(self, scope):
        with self.database.session() as session:
            row = session.scalar(select(CacheRow).filter_by(**scope))
            if row is None or row.verified_at < self.clock() - RETENTION_NS:
                return None
            ciphertext = row.cookie_ciphertext
        cookies = json.loads(self.cipher.open(ciphertext, self._associated_data(scope)))
        return SessionSnapshot(ciphertext, cookies)

    @retry_write
    def verify(self, scope, snapshot):
        with self.database.session.begin() as session:
            session.execute(update(CacheRow).filter_by(**scope, cookie_ciphertext=snapshot.ciphertext)
                            .values(verified_at=self.clock()))

    @retry_write
    def discard(self, scope, snapshot=None):
        query = delete(CacheRow).filter_by(**scope)
        if snapshot is not None:
            query = query.where(CacheRow.cookie_ciphertext == snapshot.ciphertext)
        with self.database.session.begin() as session:
            session.execute(query)

    @retry_write
    def discard_profile(self, profile):
        with self.database.session.begin() as session:
            session.execute(delete(CacheRow).filter_by(environment=self.environment, bit_profile_id=profile))

    @retry_write
    def prune(self):
        with self.database.session.begin() as session:
            session.execute(delete(CacheRow).where(CacheRow.verified_at < self.clock() - RETENTION_NS))
