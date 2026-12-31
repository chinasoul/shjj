#!/usr/bin/env python3
"""查询结果本地数据库：web/app 举报记录和车牌违法记录，按记录键增量合并。"""
import json
import os
import sqlite3
import threading
import time


class QueryStore:
    def __init__(self, path, legacy_json=None):
        self.path = path
        self.legacy_json = legacy_json
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self):
        return sqlite3.connect(self.path)

    def _ensure(self):
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            new = not os.path.exists(self.path)
            con = self._connect()
            try:
                con.execute("CREATE TABLE IF NOT EXISTS query_records ("
                            "kind TEXT NOT NULL, key TEXT NOT NULL, data TEXT NOT NULL, "
                            "updated_at INTEGER NOT NULL, PRIMARY KEY (kind, key))")
                con.commit()
                if self.legacy_json and os.path.exists(self.legacy_json):
                    if con.execute("SELECT 1 FROM query_records LIMIT 1").fetchone() is None:
                        if not self._import_legacy(con):
                            return
                    con.commit()
                    os.replace(self.legacy_json, self.legacy_json + ".migrated")
            finally:
                con.close()
            if new:
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            self._ready = True

    def _import_legacy(self, con):
        try:
            with open(self.legacy_json, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        now = int(time.time())
        for kind, bucket in data.items():
            if not isinstance(bucket, dict):
                continue
            for k, rec in bucket.items():
                if isinstance(rec, dict):
                    con.execute(
                        "INSERT INTO query_records(kind,key,data,updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(kind,key) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                        (kind, str(k), json.dumps(rec, ensure_ascii=False), now))
        return True

    def merge(self, kind, records, key):
        """把 records 合并进 kind 分组：同键更新，新键追加，旧记录保留。"""
        items = [(key(r), r) for r in records]
        items = [(k, r) for k, r in items if k]
        if not items:
            return
        self._ensure()
        with self._lock:
            con = self._connect()
            try:
                now = int(time.time())
                with con:
                    for k, r in items:
                        row = con.execute(
                            "SELECT data FROM query_records WHERE kind=? AND key=?",
                            (kind, k)).fetchone()
                        old = json.loads(row[0]) if row else {}
                        merged = {**old, **{f: v for f, v in r.items() if v not in (None, "")}}
                        con.execute(
                            "INSERT INTO query_records(kind,key,data,updated_at) VALUES(?,?,?,?) "
                            "ON CONFLICT(kind,key) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                            (kind, k, json.dumps(merged, ensure_ascii=False), now))
            finally:
                con.close()

    def load(self, kind):
        """返回 kind 分组下的全部记录（按写入时间倒序）。"""
        self._ensure()
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT data FROM query_records WHERE kind=? ORDER BY updated_at DESC",
                (kind,)).fetchall()
        finally:
            con.close()
        out = []
        for (data,) in rows:
            try:
                out.append(json.loads(data))
            except ValueError:
                pass
        return out
