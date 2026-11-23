# -*- coding: utf-8 -*-
"""五子棋对局与战绩的 sqlite 存储。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
  game_id     TEXT PRIMARY KEY,
  bid         TEXT,
  uid         TEXT,
  mode        TEXT,
  moves       TEXT,
  winner      TEXT,
  reason      TEXT,
  started_at  REAL,
  ended_at    REAL
);
CREATE TABLE IF NOT EXISTS records (
  bid TEXT,
  uid TEXT,
  wins INTEGER DEFAULT 0,
  losses INTEGER DEFAULT 0,
  draws INTEGER DEFAULT 0,
  current_streak INTEGER DEFAULT 0,
  best_streak INTEGER DEFAULT 0,
  PRIMARY KEY (bid, uid)
);
CREATE INDEX IF NOT EXISTS idx_games_ended ON games(ended_at DESC);
CREATE INDEX IF NOT EXISTS idx_games_mode ON games(mode, ended_at DESC);
"""


class GameStore:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def save_game(
        self,
        game_id,
        bid,
        uid,
        mode,
        moves,
        winner,
        reason,
        started_at,
        ended_at,
    ):
        """winner: her / human / draw。moves 为 [(row, col, player), ...]。"""
        payload = json.dumps(moves, ensure_ascii=False)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO games"
                    "(game_id, bid, uid, mode, moves, winner, reason,"
                    " started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        game_id,
                        bid,
                        uid,
                        mode,
                        payload,
                        winner,
                        reason,
                        started_at,
                        ended_at,
                    ),
                )

    def record_result(self, bid, uid, winner):
        """按“她”的视角累计战绩；current_streak 为连胜，输/平归零。"""
        with closing(self._connect()) as conn:
            with conn:
                row = conn.execute(
                    "SELECT wins, losses, draws, current_streak, best_streak"
                    " FROM records WHERE bid = ? AND uid = ?",
                    (bid, uid),
                ).fetchone()
                if row is None:
                    wins = 1 if winner == "her" else 0
                    losses = 1 if winner == "human" else 0
                    draws = 1 if winner == "draw" else 0
                    streak = 1 if winner == "her" else 0
                    conn.execute(
                        "INSERT INTO records"
                        "(bid, uid, wins, losses, draws, current_streak, best_streak)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (bid, uid, wins, losses, draws, streak, streak),
                    )
                    return

                wins = row["wins"] + (1 if winner == "her" else 0)
                losses = row["losses"] + (1 if winner == "human" else 0)
                draws = row["draws"] + (1 if winner == "draw" else 0)
                streak = row["current_streak"] + 1 if winner == "her" else 0
                best = max(row["best_streak"], streak)
                conn.execute(
                    "UPDATE records SET wins = ?, losses = ?, draws = ?,"
                    " current_streak = ?, best_streak = ?"
                    " WHERE bid = ? AND uid = ?",
                    (wins, losses, draws, streak, best, bid, uid),
                )

    def get_record(self, bid, uid):
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT wins, losses, draws, current_streak, best_streak"
                " FROM records WHERE bid = ? AND uid = ?",
                (bid, uid),
            ).fetchone()
        return dict(row) if row else None

    def all_records(self):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT bid, uid, wins, losses, draws, current_streak, best_streak"
                " FROM records ORDER BY (wins + losses + draws) DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_games(self, limit=10, mode=None, bid=None, uid=None, since=None):
        clauses = []
        params = []
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if bid:
            clauses.append("bid = ?")
            params.append(bid)
        if uid:
            clauses.append("uid = ?")
            params.append(uid)
        if since is not None:
            clauses.append("ended_at >= ?")
            params.append(since)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT game_id, bid, uid, mode, moves, winner, reason,"
                f" started_at, ended_at FROM games{where}"
                " ORDER BY ended_at DESC LIMIT ?",
                params,
            ).fetchall()
        games = []
        for row in rows:
            item = dict(row)
            try:
                item["moves"] = json.loads(item.get("moves") or "[]")
            except (TypeError, ValueError):
                item["moves"] = []
            games.append(item)
        return games

    def last_game_at(self, mode=None):
        sql = "SELECT MAX(ended_at) AS last FROM games"
        params = []
        if mode:
            sql += " WHERE mode = ?"
            params.append(mode)
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
        return row["last"] if row and row["last"] is not None else None

    def count_solo_between(self, start, end=None):
        sql = "SELECT COUNT(*) AS n FROM games WHERE mode = 'solo' AND ended_at >= ?"
        params = [start]
        if end is not None:
            sql += " AND ended_at < ?"
            params.append(end)
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
        return row["n"] if row else 0
