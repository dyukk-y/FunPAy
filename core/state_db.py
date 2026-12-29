"""
🗄 Единая база состояния бота: data/state.db (SQLite, WAL, транзакции).

Зачем. Раньше заказы рекламы, выданные заказы и «ответ после оплаты уже отправлен»
лежали в отдельных JSON-файлах. Испорченный файл читался как пустой — и следующее
сохранение стирало все заказы (или бот выдавал товар повторно). Теперь:

* запись — одна транзакция SQLite: файл не бывает «наполовину записан»;
* прочитать не удалось → исключение StorageError, а НЕ пустые данные: поверх
  настоящих заказов ничего не запишется;
* раз в несколько минут — копия базы рядом (state.db.bak); база испорчена →
  при открытии берём копию, испорченную откладываем (state.db.corrupt-<время>);
* старые JSON-файлы переносятся в базу один раз, исходник остаётся как *.migrated;
  испорченный JSON откладывается как *.corrupt-<время>, а не затирается.

Документы. Для совместимости модули работают с «документами» — JSON-значением под
именем. Имя и файл базы берутся из прежнего пути JSON: data/ad_orders.json →
база data/state.db, документ «ad_orders». Поэтому тесты, подменяющие путь на
временную папку, автоматически получают свою отдельную базу.

Плюс небольшие таблицы для сверки с FunPay (core/reconcile.py): какие заказы уже
видели и до какого сообщения дочитан каждый чат.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from utils.logger import logger

DB_NAME = "state.db"
BACKUP_EVERY_SEC = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    name    TEXT PRIMARY KEY,
    data    TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_orders (
    acc      INTEGER NOT NULL,
    order_id TEXT NOT NULL,
    ts       REAL NOT NULL,
    mode     TEXT NOT NULL DEFAULT 'auto',
    PRIMARY KEY (acc, order_id)
);
CREATE TABLE IF NOT EXISTS chat_marks (
    acc     INTEGER NOT NULL,
    chat_id TEXT NOT NULL,
    last_id INTEGER NOT NULL,
    ts      REAL NOT NULL,
    PRIMARY KEY (acc, chat_id)
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Состояние каждого заказа по автомату (modules/ad_fsm.py) и его ближайший таймер
CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,
    acc          INTEGER NOT NULL DEFAULT 0,
    kind         TEXT NOT NULL DEFAULT 'ad',
    state        TEXT NOT NULL,
    state_ts     REAL NOT NULL,
    timer_at     REAL,
    timer_action TEXT,
    chat_id      TEXT,
    buyer        TEXT,
    updated      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_timer ON orders (timer_at);
-- Входящие события и переходы автомата (журнал)
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    order_id TEXT,
    kind     TEXT NOT NULL,
    data     TEXT
);
CREATE INDEX IF NOT EXISTS events_order ON events (order_id);
-- Исходящие действия (core/actions.py): одно действие — один ключ, выполняется ровно один раз
CREATE TABLE IF NOT EXISTS actions (
    key      TEXT PRIMARY KEY,
    seq      INTEGER NOT NULL,
    order_id TEXT,
    chat     TEXT,
    kind     TEXT NOT NULL,
    payload  TEXT NOT NULL,
    status   TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at  REAL NOT NULL DEFAULT 0,
    result   TEXT,
    error    TEXT,
    created  REAL NOT NULL,
    updated  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_due ON actions (status, next_at);
CREATE INDEX IF NOT EXISTS actions_chat ON actions (chat, seq);
-- Журнал решений бота (что решил сам и почему)
CREATE TABLE IF NOT EXISTS decisions (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    order_id TEXT,
    kind     TEXT NOT NULL,
    mode     TEXT NOT NULL,
    detail   TEXT
);
CREATE TABLE IF NOT EXISTS closed_orders (
    order_id TEXT PRIMARY KEY,
    ts       REAL NOT NULL,
    counted  INTEGER NOT NULL DEFAULT 0
);
-- Чей это чат: вы продаёте (sale) или вы покупаете (purchase) — core/deal_side.py
CREATE TABLE IF NOT EXISTS chat_sides (
    acc      INTEGER NOT NULL,
    chat_id  TEXT NOT NULL,
    side     TEXT NOT NULL,
    how      TEXT NOT NULL,
    order_id TEXT,
    msg_id   INTEGER NOT NULL DEFAULT 0,
    who      TEXT,
    ts       REAL NOT NULL,
    PRIMARY KEY (acc, chat_id)
);
"""


class StorageError(RuntimeError):
    """База недоступна/испорчена — данные НЕ прочитаны (и поверх них ничего не пишем)."""


# Проблемы, о которых нужно сказать владельцу (испорченная база, испорченный JSON при переносе)
problems: List[str] = []


def _note_problem(text: str) -> None:
    logger.error(f"🗄 {text}")
    if text not in problems:
        problems.append(text)


class StateDB:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._last_backup = 0.0
        self._dirty = False

    # ─── Открытие и восстановление ──────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @staticmethod
    def _healthy(conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            return bool(row) and row[0] == "ok"
        except sqlite3.DatabaseError:
            return False

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = None
        if self.path.exists():
            try:
                conn = self._connect()
                if not self._healthy(conn):
                    raise sqlite3.DatabaseError("quick_check failed")
            except sqlite3.DatabaseError as e:
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None
                self._recover(str(e))
        if conn is None:
            conn = self._connect()
        conn.executescript(_SCHEMA)
        return conn

    def _recover(self, why: str) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bad = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(self.path) + suffix)
            if src.exists():
                try:
                    src.replace(Path(str(bad) + suffix))
                except OSError:
                    pass
        bak = self.backup_path
        if bak.exists():
            try:
                test = sqlite3.connect(str(bak))
                ok = self._healthy(test)
                test.close()
            except sqlite3.DatabaseError:
                ok = False
            if ok:
                shutil.copy2(bak, self.path)
                _note_problem(f"База {self.path.name} была повреждена ({why}) — восстановлена из копии "
                              f"{bak.name}. Испорченная отложена как {bad.name}.")
                return
        _note_problem(f"База {self.path.name} повреждена ({why}), исправной копии рядом нет — начата новая. "
                      f"Испорченная отложена как {bad.name}; заказы вернутся из резервной копии в Telegram.")

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self._conn = self._open()
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    # ─── Чтение/запись ──────────────────────────────────────────────────────

    def query(self, sql: str, args: tuple = ()) -> List[tuple]:
        with self._lock:
            try:
                return self.conn().execute(sql, args).fetchall()
            except sqlite3.DatabaseError as e:
                self.close()
                raise StorageError(f"{self.path.name}: {e}") from e

    def write(self, statements: List[Tuple[str, tuple]]) -> None:
        """Несколько изменений одной транзакцией: либо все, либо ни одного."""
        with self._lock:
            c = self.conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                for sql, args in statements:
                    c.execute(sql, args)
                c.execute("COMMIT")
            except sqlite3.DatabaseError as e:
                try:
                    c.execute("ROLLBACK")
                except Exception:
                    pass
                self.close()
                raise StorageError(f"{self.path.name}: {e}") from e
            self._dirty = True
        self.maybe_backup()

    def maybe_backup(self, force: bool = False) -> bool:
        """Копия базы рядом (state.db.bak) — не чаще раза в BACKUP_EVERY_SEC."""
        with self._lock:
            if not force and (not self._dirty or time.time() - self._last_backup < BACKUP_EVERY_SEC):
                return False
            try:
                tmp = self.backup_path.with_name(self.backup_path.name + ".tmp")
                dst = sqlite3.connect(str(tmp))
                self.conn().backup(dst)
                dst.close()
                os.replace(tmp, self.backup_path)
                self._last_backup = time.time()
                self._dirty = False
                return True
            except Exception as e:
                logger.warning(f"state_db: копия базы не сделана: {e}")
                return False

    def snapshot_bytes(self) -> bytes:
        """Целостная копия всей базы (для резервной копии в Telegram)."""
        import tempfile
        with self._lock:
            fd, name = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                dst = sqlite3.connect(name)
                self.conn().backup(dst)
                dst.close()
                return Path(name).read_bytes()
            finally:
                try:
                    os.unlink(name)
                except OSError:
                    pass

    # ─── Документы (JSON под именем) ───────────────────────────────────────

    def get_doc(self, name: str) -> Optional[Any]:
        rows = self.query("SELECT data FROM docs WHERE name=?", (name,))
        if not rows:
            return None
        try:
            return json.loads(rows[0][0])
        except ValueError as e:
            raise StorageError(f"документ {name} повреждён: {e}") from e

    def put_doc(self, name: str, value: Any) -> None:
        data = json.dumps(value, ensure_ascii=False)
        self.write([("INSERT INTO docs (name, data, updated) VALUES (?,?,?) "
                     "ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated=excluded.updated",
                     (name, data, time.time()))])

    # ─── kv ─────────────────────────────────────────────────────────────────

    def kv_get(self, key: str, default: Any = None) -> Any:
        rows = self.query("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0][0]) if rows else default

    def kv_set(self, key: str, value: Any) -> None:
        self.write([("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value, ensure_ascii=False)))])


# ──────────────────────────────────────────────────────────────────────────────
# Реестр баз по пути
# ──────────────────────────────────────────────────────────────────────────────

_dbs: Dict[str, StateDB] = {}
_dbs_lock = threading.Lock()


def db_at(directory: Union[str, Path]) -> StateDB:
    path = (Path(directory) / DB_NAME).resolve()
    with _dbs_lock:
        db = _dbs.get(str(path))
        if db is None:
            db = _dbs[str(path)] = StateDB(path)
        return db


def default_db() -> StateDB:
    return db_at(Path(__file__).resolve().parent.parent / "data")


def close_all() -> None:
    """Закрыть все соединения (тесты; перед восстановлением базы из копии)."""
    with _dbs_lock:
        for db in _dbs.values():
            db.close()
        _dbs.clear()


# ──────────────────────────────────────────────────────────────────────────────
# Документ, который раньше был JSON-файлом
# ──────────────────────────────────────────────────────────────────────────────

class JsonDoc:
    """
    Документ в state.db вместо JSON-файла. path_getter возвращает ПРЕЖНИЙ путь JSON
    (функция — чтобы подмена пути в тестах работала): база — в той же папке,
    имя документа — имя файла без расширения. Первый доступ переносит старый файл.
    """

    def __init__(self, path_getter: Callable[[], Path], default_factory: Callable[[], Any] = dict) -> None:
        self._path_getter = path_getter
        self._default = default_factory
        self._migrated: set = set()
        self._lock = threading.RLock()

    def _where(self) -> Tuple[StateDB, str, Path]:
        p = Path(self._path_getter())
        return db_at(p.parent), p.stem, p

    def _migrate(self, db: StateDB, name: str, legacy: Path) -> None:
        key = f"{db.path}:{name}"
        if key in self._migrated:
            return
        if db.get_doc(name) is None:
            value, used = None, None
            for cand in (legacy, legacy.with_suffix(".tmp"), legacy.with_name(legacy.name + ".bak")):
                if not cand.exists():
                    continue
                try:
                    value = json.loads(cand.read_text(encoding="utf-8"))
                    used = cand
                    break
                except Exception as e:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    bad = cand.with_name(f"{cand.name}.corrupt-{stamp}")
                    try:
                        cand.replace(bad)
                    except OSError:
                        pass
                    _note_problem(f"Файл {cand.name} повреждён ({type(e).__name__}) — отложен как {bad.name}, "
                                  "в базу не перенесён.")
            if value is not None:
                db.put_doc(name, value)
                try:
                    used.replace(used.with_name(used.name + ".migrated"))
                except OSError:
                    pass
                logger.info(f"🗄 {used.name} перенесён в {db.path.name} (исходник: {used.name}.migrated)")
        self._migrated.add(key)

    def load(self) -> Any:
        """Значение документа. База недоступна → StorageError (не пустое значение!)."""
        with self._lock:
            db, name, legacy = self._where()
            self._migrate(db, name, legacy)
            value = db.get_doc(name)
            return self._default() if value is None else value

    def save(self, value: Any) -> None:
        with self._lock:
            db, name, legacy = self._where()
            self._migrate(db, name, legacy)
            db.put_doc(name, value)

    def db(self) -> StateDB:
        return self._where()[0]
