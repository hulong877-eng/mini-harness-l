"""卡 18：会话全文检索（SQLite FTS5）。

索引的是 `sessions/<id>/session.jsonl` 里的 user_message / assistant_message 正文，
一条消息一行。增量策略：只处理 mtime 或大小变化过的会话文件；会话被删掉时清掉它的行。

搜索用 FTS5 的 snippet()，返回带高亮的片段，避免把整条消息塞进终端。
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Hit:
    session_id: str
    turn_id: str
    role: str
    snippet: str


class SessionIndex:
    def __init__(self, db_path: Path, sessions_root: Path) -> None:
        self.db_path = Path(db_path)
        self.sessions_root = Path(sessions_root)

    # ---------- 连接 ----------

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        # 默认的 unicode61 会把整段中文当成一个 token，"部署" 永远搜不到。
        # trigram 支持子串匹配，代价是查询至少 3 个字符（短查询走 LIKE 回退）。
        existing = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'messages'"
        ).fetchone()
        if existing and "trigram" not in (existing[0] or ""):
            conn.execute("DROP TABLE messages")  # 索引是缓存，重建即可
            existing = None
        try:
            if not existing:
                conn.execute(
                    "CREATE VIRTUAL TABLE messages USING fts5("
                    "session_id UNINDEXED, turn_id UNINDEXED, role UNINDEXED, "
                    "ts UNINDEXED, text, tokenize='trigram')"
                )
        except sqlite3.OperationalError as exc:  # 没有 FTS5 / 没有 trigram
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE messages USING fts5("
                    "session_id UNINDEXED, turn_id UNINDEXED, role UNINDEXED, ts UNINDEXED, text)"
                )
            except sqlite3.OperationalError as inner:
                conn.close()
                raise RuntimeError(f"SQLite 没有 FTS5 支持: {inner}") from exc
        # FTS5 虚拟表**不支持 LIKE 扫描**（会静默返回空），
        # 而 trigram 分词要求查询 ≥3 字符。中文两字词（"部署""压缩"）是最常见的
        # 查询形态，所以另存一张普通表专门做短查询的子串匹配。
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages_plain ("
            "session_id TEXT, turn_id TEXT, role TEXT, ts TEXT, text TEXT)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_plain_session ON messages_plain(session_id)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS indexed ("
            "session_id TEXT PRIMARY KEY, mtime REAL, size INTEGER)"
        )
        conn.commit()
        return conn

    # ---------- 建索引 ----------

    def _session_files(self) -> dict[str, Path]:
        if not self.sessions_root.is_dir():
            return {}
        found: dict[str, Path] = {}
        for entry in self.sessions_root.iterdir():
            log = entry / "session.jsonl"
            if log.is_file():
                found[entry.name] = log
        return found

    def _rows_for(self, session_id: str, path: Path) -> list[tuple[str, str, str, str, str]]:
        rows: list[tuple[str, str, str, str, str]] = []
        turn = "?"
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = event.get("type")
            if kind == "turn_start":
                turn = str(event.get("payload", {}).get("turn_id", "?"))
            elif kind in {"user_message", "assistant_message"}:
                text = str(event.get("payload", {}).get("text") or "")
                if not text.strip():
                    continue
                role = "user" if kind == "user_message" else "assistant"
                rows.append((session_id, turn, role, str(event.get("ts", "")), text))
        return rows

    def rebuild(self, force: bool = False) -> dict[str, int]:
        """增量建索引。返回 {indexed, skipped, removed}。"""
        conn = self._connect()
        try:
            known = {
                row[0]: (row[1], row[2])
                for row in conn.execute("SELECT session_id, mtime, size FROM indexed")
            }
            files = self._session_files()
            indexed = skipped = removed = 0

            for session_id, path in files.items():
                stat = path.stat()
                previous = known.get(session_id)
                if not force and previous == (stat.st_mtime, stat.st_size):
                    skipped += 1
                    continue
                conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM messages_plain WHERE session_id = ?", (session_id,))
                rows = self._rows_for(session_id, path)
                conn.executemany(
                    "INSERT INTO messages (session_id, turn_id, role, ts, text) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
                conn.executemany(
                    "INSERT INTO messages_plain (session_id, turn_id, role, ts, text) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
                conn.execute(
                    "INSERT OR REPLACE INTO indexed (session_id, mtime, size) VALUES (?, ?, ?)",
                    (session_id, stat.st_mtime, stat.st_size),
                )
                indexed += 1

            for session_id in list(known):
                if session_id in files:
                    continue
                conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM messages_plain WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM indexed WHERE session_id = ?", (session_id,))
                removed += 1

            conn.commit()
            return {"indexed": indexed, "skipped": skipped, "removed": removed}
        finally:
            conn.close()

    # ---------- 检索 ----------

    def search(self, query: str, limit: int = 20) -> list[Hit]:
        if not query.strip():
            return []
        conn = self._connect()
        try:
            if len(query.strip()) < 3:
                # trigram 至少要 3 个字符；短查询走普通表做子串匹配
                pattern = f"%{query.strip()}%"
                rows = conn.execute(
                    "SELECT session_id, turn_id, role, substr(text, 1, 120) "
                    "FROM messages_plain WHERE text LIKE ? LIMIT ?",
                    (pattern, limit),
                ).fetchall()
                return [Hit(*row) for row in rows]
            try:
                rows = conn.execute(
                    "SELECT session_id, turn_id, role, "
                    "snippet(messages, 4, '[', ']', '…', 12) "
                    "FROM messages WHERE messages MATCH ? ORDER BY rank LIMIT ?",
                    (f'"{query}"', limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []  # 查询语法错误（例如只有标点）就当没命中
            return [Hit(*row) for row in rows]
        finally:
            conn.close()

    def stats(self) -> dict[str, int]:
        conn = self._connect()
        try:
            total = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            sessions = conn.execute("SELECT count(*) FROM indexed").fetchone()[0]
            return {"messages": total, "sessions": sessions}
        finally:
            conn.close()


def export_markdown(log_path: Path) -> str:
    """把一个会话导成 markdown（user/assistant 交替，工具调用折叠）。"""
    lines: list[str] = [f"# 会话 {log_path.parent.name}", ""]
    for raw in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        payload = event.get("payload", {}) or {}
        if kind == "user_message":
            source = payload.get("source")
            label = "用户" if source == "user" else f"注入({source})"
            lines.append(f"## {label}")
            lines.append(str(payload.get("text") or "").strip())
            lines.append("")
        elif kind == "assistant_message":
            text = str(payload.get("text") or "").strip()
            calls = payload.get("tool_calls") or []
            if text:
                lines.append("## 助手")
                lines.append(text)
                lines.append("")
            for call in calls:
                lines.append(f"- 🔧 `{call.get('name')}`")
            if calls:
                lines.append("")
        elif kind == "tool_result":
            name = payload.get("name")
            content = str(payload.get("content") or "")
            head = [line[:160] for line in content.splitlines()[:3]]
            if payload.get("is_error"):
                lines.append(f"- {name} (ERR): " + (" / ".join(head) if head else "(no output)"))
            else:
                lines.append(f"- {name}: " + (" / ".join(head) if head else "(no output)"))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def search_timed(index: SessionIndex, query: str, limit: int = 20) -> tuple[list[Hit], float]:
    started = time.perf_counter()
    hits = index.search(query, limit)
    return hits, (time.perf_counter() - started) * 1000
