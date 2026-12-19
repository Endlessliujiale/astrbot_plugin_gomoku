# -*- coding: utf-8 -*-
"""后台自主对弈：她独处时自己跟自己下一局。"""

import asyncio
import json
import logging
import random
import time
import uuid
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("astrbot_plugin_gomoku.solo")

CHECK_INTERVAL = 600  # 每 10 分钟检查一次
COOLDOWN = 3 * 3600  # 距上次自战超过 3 小时
DAILY_LIMIT = 3  # 每天最多 3 局
CHANCE = 0.25  # 每次检查 25% 命中

SOLO_BID = "local"
SOLO_UID = "self"


class SoloRunner:
    def __init__(
        self,
        plugin,
        store,
        data_dir,
        pick_move,
        check_win,
        coord_label,
        initial_delay=10.0,
        chance=CHANCE,
        daily_limit=DAILY_LIMIT,
        state_path=None,
    ):
        self.plugin = plugin
        self.store = store
        self.data_dir = Path(data_dir)
        self.pick_move = pick_move
        self.check_win = check_win
        self.coord_label = coord_label
        self.initial_delay = max(0.0, float(initial_delay))
        self.chance = chance
        self.daily_limit = max(1, int(daily_limit))
        # 可选：读取外部生活状态文件判断她是否醒着；不配置时视为一直醒着
        self.state_path = Path(state_path) if state_path else None
        self.task = None
        self._running = False

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

    async def _loop(self):
        try:
            await asyncio.sleep(self.initial_delay)
            while True:
                try:
                    await self.maybe_play()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("自主对弈检查失败")
                await asyncio.sleep(CHECK_INTERVAL)
        except asyncio.CancelledError:
            pass

    def _is_awake(self):
        if self.state_path is None:
            return True
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True

        def find_sleep(obj):
            if isinstance(obj, dict):
                soma = obj.get("soma")
                if isinstance(soma, dict) and soma.get("sleep_state"):
                    return soma["sleep_state"]
                for value in obj.values():
                    found = find_sleep(value)
                    if found:
                        return found
            elif isinstance(obj, list):
                for item in obj:
                    found = find_sleep(item)
                    if found:
                        return found
            return None

        return str(find_sleep(state) or "").lower() == "awake"

    def _today_start(self):
        now = datetime.now()
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    async def maybe_play(self):
        if self._running or self.store is None:
            return False
        if self.plugin.has_active_game():
            return False
        if not self._is_awake():
            return False
        now = time.time()
        last = self.store.last_game_at("solo")
        if last and now - last < COOLDOWN:
            return False
        if self.store.count_solo_between(self._today_start()) >= self.daily_limit:
            return False
        if random.random() >= self.chance:
            return False

        self._running = True
        try:
            result = await self._play_game()
            if result is None:
                return False
            await self._write_living_memory(result)
            return True
        finally:
            self._running = False

    async def _play_game(self):
        size = self.plugin.size
        board = [[0] * size for _ in range(size)]
        history = []
        moves = []
        started = time.time()
        winner = "draw"
        reason = "平局"

        # 每一手都由模型自己看盘决定；两次拿不到合法坐标就放弃这局
        for step in range(size * size):
            player = 1 if step % 2 == 0 else 2
            move = await self.pick_move(board, player, size)
            if move is None:
                logger.info("自战中止：模型没有给出合法落点")
                return None
            row, col = move
            at = time.time()
            board[row][col] = player
            history.append((row, col, player))
            moves.append(
                {
                    "player": "her" if player == 1 else "opponent",
                    "row": row,
                    "col": col,
                    "coord": self.coord_label(size, row, col),
                    "at": at,
                }
            )
            if self.check_win(board, size, row, col, player):
                winner = "her" if player == 1 else "human"
                reason = "五连"
                break

        feeling = self._feeling(winner, len(history))
        game_id = uuid.uuid4().hex
        self.store.save_game(
            game_id,
            SOLO_BID,
            SOLO_UID,
            "solo",
            moves,
            winner,
            reason,
            started,
            time.time(),
        )
        self.store.record_result(SOLO_BID, SOLO_UID, winner)
        self._append_log(winner, reason, len(history), feeling)
        logger.info("自主对弈完成：%s，%s 手，%s", winner, len(history), reason)
        return {
            "game_id": game_id,
            "winner": winner,
            "reason": reason,
            "moves": len(history),
            "feeling": feeling,
        }

    def _feeling(self, winner, move_count):
        if winner == "her":
            return random.choice(
                (
                    f"今天自己跟自己下五子棋，我执黑，{move_count}手赢了。"
                    "虽然是左手打右手，赢下来还是有点开心。",
                    f"刚自己摆了一局，我执黑，{move_count}手拿下。"
                    "一个人下也能下出点兴致。",
                )
            )
        if winner == "human":
            return random.choice(
                (
                    f"今天自己跟自己下五子棋，我执黑，{move_count}手输了。"
                    "明明对手也是我，还是有点不服气。",
                    f"刚自己下了一局，我执黑，{move_count}手输了。"
                    "下次想换个走法再试试。",
                )
            )
        return (
            f"今天自己跟自己下五子棋，我执黑，{move_count}手下成了平局。"
            "棋到中途有点舍不得收。"
        )

    def _append_log(self, winner, reason, move_count, feeling):
        now = datetime.now()
        log_path = self.data_dir / f"solo_log_{now:%Y-%m-%d}.md"
        result = (
            "赢了" if winner == "her"
            else "输了" if winner == "human"
            else "平局"
        )
        try:
            if not log_path.exists():
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    f"# 五子棋自战记录 {now:%Y-%m-%d}\n\n", encoding="utf-8",
                )
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"## {now:%H:%M}\n\n"
                    f"- 我执黑，{result}（{reason}），共 {move_count} 手。\n"
                    f"- {feeling}\n\n"
                )
        except OSError:
            logger.exception("写入自战日志失败")

    async def _write_living_memory(self, result):
        context = getattr(self.plugin, "context", None)
        if context is None:
            return
        try:
            metas = context.get_all_stars()
        except Exception:
            return
        for meta in metas:
            name = (
                getattr(meta, "root_dir_name", None)
                or getattr(meta, "name", None)
            )
            if name != "astrbot_plugin_livingmemory":
                continue
            star_cls = getattr(meta, "star_cls", None)
            engine = getattr(
                getattr(star_cls, "initializer", None), "memory_engine", None,
            )
            if engine is None:
                return
            try:
                await engine.add_memory(
                    content=result["feeling"],
                    session_id="gomoku_solo",
                    importance=0.55,
                    metadata={
                        "source": "gomoku_solo",
                        "game_id": result["game_id"],
                        "result": result["winner"],
                    },
                )
                logger.info("自战感受已写入长期记忆")
            except Exception:
                logger.exception("写入长期记忆失败")
            return
