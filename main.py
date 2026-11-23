# -*- coding: utf-8 -*-
"""五子棋（人机）— AstrBot 4.x

对话式触发，不需要记指令：
    “来下五子棋吗” / “陪我玩一局五子棋”  → 自动开局，回复棋盘
    “H8” / “我下 H8” / “8,8”              → 落子
    “悔棋” / “认输” / “不玩了” / “重开” / “棋盘”

实现要点：
- 每个群/私聊一局，状态只存在内存里，AstrBot 重启后清空
- AI 使用启发式棋型评分（活四、冲四、活三…），不调用 LLM，不花 token
- 棋盘用 Pillow 画成图片，避免 QQ 等平台文本表格错位
- 对局写入 sqlite（games / records），结束、认输、超时都会落盘
- 后台自主对弈：她独处时自己跟自己下一局，只记录结果，不发消息
- 每次 LLM 请求把“她自己下过的棋”写进 system prompt，供人格回忆
"""

import asyncio
import hashlib
import logging
import random
import re
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import astrbot.api.message_components as Comp
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

from .solo import SoloRunner
from .store import GameStore

logger = logging.getLogger("astrbot_plugin_gomoku")

PLUGIN_NAME = "astrbot_plugin_gomoku"

SOLO_BID = "local"
SOLO_UID = "self"

FORBIDDEN_REPLACEMENTS = (
    ("打分函数", "判断"),
    ("评分函数", "判断"),
    ("函数", "判断"),
    ("评分", "判断"),
    ("打分", "判断"),
    ("算法", "棋路"),
    ("插件", "设置"),
    ("程序", "我"),
)


def clean_line(text):
    """所有对外台词统一过一遍，避免出现实现细节词。"""
    text = str(text)
    for old, new in FORBIDDEN_REPLACEMENTS:
        text = text.replace(old, new)
    return text

EMPTY, BLACK, WHITE = 0, 1, 2
HUMAN, AI = BLACK, WHITE
COLUMN_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIRECTIONS = ((0, 1), (1, 0), (1, 1), (1, -1))

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)

# 消息里出现这些词时只给 LLM 工具参考，不再自动开局
COORD_TOKEN_RE = re.compile(r"[A-Za-z]\s*\d{1,2}|\d{1,2}\s*[,， ]\s*\d{1,2}")

START_LINES = (
    "好啊，来一局。你执黑先手，落子直接发 H8 这种坐标就行。",
    "嗯，陪你下。你先走，黑子归你。",
    "来嘛，我正好也想下。你黑我白，报个坐标就开始。",
)
RESTART_LINES = (
    "行，重新来。你先。",
    "好，摆新的。你执黑。",
)
AI_MOVE_LINES = (
    "我下 {coord}，该你了。",
    "{coord}。轮到你了。",
    "那我走 {coord}，该你。",
)
WIN_LINES = (
    "你赢了，五子连珠。",
    "这局你赢了。",
    "行啊，这局我拦不住，你赢了。",
)
LOSE_LINES = (
    "我赢了。",
    "五子连珠，这局归我。",
    "这局我拿下了，再来一盘？",
)
UNDO_LINES = (
    "行，悔一手。该你了。",
    "好，退回去。该你了。",
)
RESIGN_LINES = (
    "好，这局算你认输。",
    "那就到这，下一局再认真。",
)
BOARD_LINES = (
    "现在的局面。",
    "棋盘在这。",
)


def extract_coord(text, size):
    """从“我下 H8 吧”“8,8”这类自然表达里抠出坐标。"""
    for match in COORD_TOKEN_RE.finditer(text or ""):
        point = parse_coord(match.group(0), size)
        if point is not None:
            return point
    return None

# (棋型, 分值)，'1'=自己，'0'=空位，'2'=对手或墙
PATTERNS = (
    ("11111", 5_000_000),
    ("011110", 500_000),  # 活四
    ("011112", 60_000),  # 冲四
    ("211110", 60_000),
    ("11011", 60_000),
    ("10111", 60_000),
    ("11101", 60_000),
    ("011100", 25_000),  # 活三
    ("001110", 25_000),
    ("010110", 25_000),
    ("011010", 25_000),
    ("001112", 3_000),  # 眠三
    ("211100", 3_000),
    ("010112", 3_000),
    ("211010", 3_000),
    ("011012", 3_000),
    ("210110", 3_000),
    ("10011", 3_000),
    ("11001", 3_000),
    ("10101", 3_000),
    ("001100", 1_200),  # 活二
    ("010100", 1_000),
    ("001010", 1_000),
    ("000112", 100),  # 眠二
    ("211000", 100),
    ("001012", 100),
    ("210100", 100),
    ("010012", 100),
    ("210010", 100),
    ("10001", 100),
)


@dataclass
class Game:
    size: int
    human_id: str
    human_name: str
    board: list
    history: list = field(default_factory=list)
    last_move: tuple | None = None
    over: bool = False
    winner: int = 0  # 0 无，1 人，2 AI，3 平局
    end_reason: str = ""
    updated_at: float = field(default_factory=time.time)
    game_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    bid: str = "default"
    started_at: float = field(default_factory=time.time)
    recorded: bool = False
    move_times: list = field(default_factory=list)
    umo: str = ""


def cn_num(value):
    """1-10 转中文，用来拼“两局”“三局”这类记忆句子。"""
    mapping = {
        1: "一", 2: "两", 3: "三", 4: "四", 5: "五",
        6: "六", 7: "七", 8: "八", 9: "九", 10: "十",
    }
    return mapping.get(value, str(value))


def in_bounds(row, col, size):
    return 0 <= row < size and 0 <= col < size


def coord_label(size, row, col):
    return f"{COLUMN_LABELS[col]}{row + 1}"


def parse_coord(text, size):
    """解析 H8 / 8,8 / 8 8 三种写法，返回 (row, col)。"""
    text = (text or "").strip().upper().replace("，", ",")
    if not text:
        return None
    match = re.fullmatch(r"([A-Z])\s*(\d{1,2})", text)
    if match:
        col = COLUMN_LABELS.find(match.group(1))
        row = int(match.group(2)) - 1
    else:
        match = re.fullmatch(r"\(?(\d{1,2})\s*[, ]\s*(\d{1,2})\)?", text)
        if not match:
            return None
        row = int(match.group(1)) - 1
        col = int(match.group(2)) - 1
    if not in_bounds(row, col, size):
        return None
    return row, col


def check_win(board, size, row, col, player):
    for dr, dc in DIRECTIONS:
        count = 1
        for sign in (1, -1):
            rr, cc = row + dr * sign, col + dc * sign
            while in_bounds(rr, cc, size) and board[rr][cc] == player:
                count += 1
                rr += dr * sign
                cc += dc * sign
        if count >= 5:
            return True
    return False


def candidate_moves(board, size, distance=2):
    stones = [
        (row, col)
        for row in range(size)
        for col in range(size)
        if board[row][col] != EMPTY
    ]
    if not stones:
        # 空盘：在中心附近随机取点，避免每局第一手都落在同一个位置
        center = size // 2
        span = 2 if size >= 15 else 1
        pool = [
            (center + dr, center + dc)
            for dr in range(-span, span + 1)
            for dc in range(-span, span + 1)
            if in_bounds(center + dr, center + dc, size)
        ]
        random.shuffle(pool)
        return pool
    seen = set()
    for row, col in stones:
        for dr in range(-distance, distance + 1):
            for dc in range(-distance, distance + 1):
                rr, cc = row + dr, col + dc
                if in_bounds(rr, cc, size) and board[rr][cc] == EMPTY:
                    seen.add((rr, cc))
    if not seen:
        return [
            (row, col)
            for row in range(size)
            for col in range(size)
            if board[row][col] == EMPTY
        ]
    return list(seen)


def _line_for(board, size, row, col, dr, dc, player, radius=4):
    """以 (row, col) 落子为中心，取一条 9 格的相对棋型串。"""
    chars = []
    for offset in range(-radius, radius + 1):
        rr, cc = row + dr * offset, col + dc * offset
        if offset == 0:
            chars.append("1")
        elif in_bounds(rr, cc, size):
            value = board[rr][cc]
            if value == player:
                chars.append("1")
            elif value == EMPTY:
                chars.append("0")
            else:
                chars.append("2")
        else:
            chars.append("2")
    return "".join(chars), radius


def _line_score(line, center):
    total = 0
    for pattern, value in PATTERNS:
        start = 0
        while True:
            index = line.find(pattern, start)
            if index == -1:
                break
            if index <= center < index + len(pattern):
                if value >= 5_000_000:
                    return value
                total += value
                break
            start = index + 1
    return total


def evaluate_point(board, size, row, col, player):
    total = 0
    for dr, dc in DIRECTIONS:
        line, center = _line_for(board, size, row, col, dr, dc, player)
        total += _line_score(line, center)
    return total


def choose_move_for(board, size, player, opponent, difficulty="normal"):
    """给指定一方选点；自对弈时两侧都走这个函数。"""
    moves = candidate_moves(board, size)
    if not moves:
        return None

    scored = []
    for row, col in moves:
        attack = evaluate_point(board, size, row, col, player)
        defense = evaluate_point(board, size, row, col, opponent)
        scored.append(
            {
                "row": row,
                "col": col,
                "attack": attack,
                "defense": defense,
                "score": attack,
            }
        )

    # 能直接连五就先赢，任何难度都执行
    for item in scored:
        if item["attack"] >= 5_000_000:
            return item["row"], item["col"]

    weight = {"easy": 0.55, "normal": 0.9, "hard": 1.0}.get(difficulty, 0.9)
    for item in scored:
        item["score"] = item["attack"] + item["defense"] * weight
    scored.sort(key=lambda item: item["score"], reverse=True)

    if difficulty == "easy":
        # 从前 5 个里随机，给对手留出漏防和翻盘空间
        pick = random.choice(scored[: min(5, len(scored))])
        return pick["row"], pick["col"]

    if difficulty == "hard":
        # 多算一步：走完之后看对手最强反击，避免送活四
        best = None
        for item in scored[:8]:
            board[item["row"]][item["col"]] = player
            threat = 0
            for row, col in candidate_moves(board, size):
                threat = max(threat, evaluate_point(board, size, row, col, opponent))
            board[item["row"]][item["col"]] = EMPTY
            value = item["score"] - threat * 0.6
            if best is None or value > best[0]:
                best = (value, item["row"], item["col"])
        return best[1], best[2]

    # normal：分数接近时随机，避免同一局面永远走同一步
    top = scored[: min(3, len(scored))]
    if len(top) > 1:
        best_score = top[0]["score"] or 1
        for item in top:
            # 越接近最优，扰动越小；叠加少量随机把同分项打散
            item["jittered"] = (
                item["score"] * random.uniform(0.82, 1.12)
                + random.random() * best_score * 0.06
            )
        top.sort(key=lambda x: x["jittered"], reverse=True)
    return top[0]["row"], top[0]["col"]


def choose_move(board, size, difficulty="normal"):
    """人机对局：她执白，用户执黑。"""
    return choose_move_for(board, size, AI, HUMAN, difficulty)


def _font(size):
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _star_points(size):
    if size == 15:
        return ((3, 3), (3, 11), (11, 3), (11, 11), (7, 7))
    if size == 19:
        return (
            (3, 3), (3, 9), (3, 15),
            (9, 3), (9, 9), (9, 15),
            (15, 3), (15, 9), (15, 15),
        )
    return ()


def render_board(game, status, out_path):
    """画棋盘并保存 PNG，返回保存路径。"""
    size = game.size
    cell = 40 if size <= 15 else 34
    margin = 56
    board_px = cell * (size - 1)
    width = margin * 2 + board_px
    status_h = 50
    height = margin + board_px + 30 + status_h + 12

    image = Image.new("RGB", (width, height), "#e8c98f")
    draw = ImageDraw.Draw(image)

    # 木纹：低对比斜纹，别抢棋子的视觉
    for offset in range(-height, width, 48):
        draw.line((offset, 0, offset + height, height), fill="#e4c386", width=9)

    draw.rectangle(
        (margin - 18, margin - 18, margin + board_px + 18, margin + board_px + 18),
        outline="#a9743a",
        width=3,
    )

    grid_color = "#6b4a28"
    for index in range(size):
        x = margin + index * cell
        y = margin + index * cell
        line_width = 3 if index in (0, size - 1) else 1
        draw.line((x, margin, x, margin + board_px), fill=grid_color, width=line_width)
        draw.line((margin, y, margin + board_px, y), fill=grid_color, width=line_width)

    for row, col in _star_points(size):
        x = margin + col * cell
        y = margin + row * cell
        radius = max(3, cell // 10)
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill="#4a2f18")

    coord_font = _font(14)
    label_color = "#5c3d1f"
    for index in range(size):
        x = margin + index * cell
        y = margin + index * cell
        draw.text(
            (x, margin - 27), COLUMN_LABELS[index],
            font=coord_font, fill=label_color, anchor="mm",
        )
        draw.text(
            (margin - 30, y), str(index + 1),
            font=coord_font, fill=label_color, anchor="mm",
        )

    stone_radius = int(cell * 0.42)
    highlight_radius = max(2, stone_radius // 3)
    for row in range(size):
        for col in range(size):
            value = game.board[row][col]
            if value == EMPTY:
                continue
            x = margin + col * cell
            y = margin + row * cell
            box = (x - stone_radius, y - stone_radius, x + stone_radius, y + stone_radius)
            hx = x - stone_radius // 2
            hy = y - stone_radius // 2
            highlight = (
                hx - highlight_radius, hy - highlight_radius,
                hx + highlight_radius, hy + highlight_radius,
            )
            if value == BLACK:
                draw.ellipse(box, fill="#1f1f22", outline="#000000")
                draw.ellipse(highlight, fill="#5c5c62")
            else:
                draw.ellipse(box, fill="#f8f3e6", outline="#b0a58c", width=2)
                draw.ellipse(highlight, fill="#ffffff")

    if game.last_move:
        row, col = game.last_move
        x = margin + col * cell
        y = margin + row * cell
        marker = max(3, cell // 11)
        draw.ellipse((x - marker, y - marker, x + marker, y + marker), fill="#e53935")

    bar_top = margin + board_px + 30
    draw.rounded_rectangle(
        (margin // 2, bar_top, width - margin // 2, bar_top + status_h),
        radius=10,
        fill="#3b2a19",
    )
    font_size = 17
    font = _font(font_size)
    while font_size > 11 and draw.textlength(status, font=font) > width - margin - 24:
        font_size -= 1
        font = _font(font_size)
    draw.text(
        (width // 2, bar_top + status_h // 2),
        status, font=font, fill="#f6e7c8", anchor="mm",
    )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(out_path, format="PNG")
    return out_path


def _to_bool(value, default=True):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off")
    return bool(value)


@register(
    PLUGIN_NAME,
    "Endlessliujiale",
    "由 LLM 判断是否开局的人机五子棋，支持后台自主对弈、战绩落盘和长期记忆",
    "1.4.0",
)
class GomokuPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        conf = config or {}

        try:
            size = int(conf.get("board_size") or 15)
        except (TypeError, ValueError):
            size = 15
        self.size = size if size in (15, 19) else 15

        difficulty = str(conf.get("ai_difficulty") or "normal").strip().lower()
        difficulty = {"简单": "easy", "普通": "normal", "困难": "hard"}.get(
            difficulty, difficulty,
        )
        self.difficulty = (
            difficulty if difficulty in ("easy", "normal", "hard") else "normal"
        )

        self.allow_undo = _to_bool(conf.get("allow_undo"), True)
        try:
            self.idle_timeout = max(0.0, float(conf.get("idle_timeout_minutes") or 30) * 60)
        except (TypeError, ValueError):
            self.idle_timeout = 30 * 60

        self.solo_enabled = _to_bool(conf.get("solo_enabled"), True)
        try:
            self.solo_initial_delay = max(
                1.0, float(conf.get("solo_initial_delay_seconds") or 10),
            )
        except (TypeError, ValueError):
            self.solo_initial_delay = 10.0
        try:
            self.solo_daily_limit = max(
                1, int(conf.get("solo_daily_limit") or 3),
            )
        except (TypeError, ValueError):
            self.solo_daily_limit = 3
        try:
            self.solo_probability = min(
                1.0, max(0.0, float(conf.get("solo_probability") or 0.25)),
            )
        except (TypeError, ValueError):
            self.solo_probability = 0.25
        self.solo_state_path = str(conf.get("solo_state_path") or "").strip()

        try:
            self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        except Exception:
            self.data_dir = Path(tempfile.gettempdir()) / "astrbot_gomoku_data"
        self.board_dir = self.data_dir / "boards"
        self.board_dir.mkdir(parents=True, exist_ok=True)

        self.store = None
        try:
            self.store = GameStore(self.data_dir / "games.db")
        except Exception:
            logger.exception("五子棋数据库初始化失败，战绩将不会保存")

        self.games: dict[str, Game] = {}
        self.lock = asyncio.Lock()
        self._solo_runner = None
        self._last_user_activity = 0.0
        self._last_reply_text = ""

        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/stats",
                self._api_stats,
                ["GET"],
                "五子棋战绩面板",
            )
        except Exception:
            logger.debug("注册战绩面板接口失败", exc_info=True)

    async def initialize(self):
        """插件激活后启动后台自主对弈。"""
        if not self.solo_enabled or self.store is None:
            return
        if self._solo_runner is None:
            self._solo_runner = SoloRunner(
                plugin=self,
                store=self.store,
                data_dir=self.data_dir,
                choose_move=choose_move_for,
                check_win=check_win,
                coord_label=coord_label,
                initial_delay=self.solo_initial_delay,
                chance=self.solo_probability,
                daily_limit=self.solo_daily_limit,
                state_path=self.solo_state_path or None,
            )
        self._solo_runner.start()

    # ---------- 对话入口 ----------

    @filter.command("五子棋", alias={"下棋"})
    async def gomoku_cmd(self, event: AstrMessageEvent):
        """显式命令入口；自然语言是否开局交给 LLM 工具判断。"""
        text = str(event.get_message_str() or "").strip()
        for prefix in ("/五子棋", "五子棋", "/下棋", "下棋"):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                break
        if not text:
            yield event.plain_result(
                "想下就说“开始”，落子发 H8 这种坐标；也可以直接跟我说“陪我下一局”。"
            )
            return
        if text in ("开始", "开局", "新局", "新开"):
            text = "来一局五子棋"
        self._last_user_activity = time.time()
        key = event.unified_msg_origin
        async with self.lock:
            self._purge_expired()
            result = self._handle_chat(event, self.games.get(key), text, key)
        if result is not None:
            yield result

    @filter.command("战绩", alias={"五子棋战绩"})
    async def stats_cmd(self, event: AstrMessageEvent):
        """读回与当前用户的战绩。"""
        yield self._stats_reply(event)

    # ---------- LLM 工具：是否开局、是否落子交给模型判断 ----------

    def _game_for(self, event):
        return self.games.get(event.unified_msg_origin)

    async def _send_board_message(self, event, game, note="", text=""):
        path = self._render_path(event.unified_msg_origin)
        render_board(game, clean_line(self._status(game, note)), path)
        parts = []
        if text:
            parts.append(Comp.Plain(clean_line(text)))
        parts.append(Comp.Image(file=path.resolve().as_posix()))
        await event.send(MessageChain(parts))

    @filter.llm_tool(name="gomoku_start")
    async def gomoku_start_tool(self, event: AstrMessageEvent):
        """开始一局五子棋。只有用户明确邀请你下棋时才调用；如果只是提到五子棋、介绍功能，不要调用。"""
        key = event.unified_msg_origin
        async with self.lock:
            self._purge_expired()
            game = self.games.get(key)
            if game and not game.over:
                await self._send_board_message(
                    event, game, "当前局面", "已经有一局了，先下完这局吧。",
                )
                return "已经有一局，棋盘已发。"
            game = self._new_game(event)
            self.games[key] = game
            line = random.choice(START_LINES)
            await self._send_board_message(event, game, "新局开始", line)
        return "新局已开始，棋盘已发。用户执黑先手。请自然接一句，不要重复规则。"

    @filter.llm_tool(name="gomoku_move")
    async def gomoku_move_tool(self, event: AstrMessageEvent, coord: str):
        """在五子棋对局里替用户落子。只有用户给出坐标或明确说“下这里”时调用。

        Args:
            coord(string): 坐标，例如 H8、8,8 或 8 8
        """
        key = event.unified_msg_origin
        async with self.lock:
            game = self.games.get(key)
            if not game or game.over:
                return "现在没有进行中的对局。"
            if str(event.get_sender_id()) != game.human_id:
                return "这局不是你开的，不能替你落子。"
            point = extract_coord(coord, game.size)
            if point is None:
                return "坐标没看懂，用 H8、8,8 或 8 8。"
            before = len(game.history)
            self._handle_move(event, game, point)
            if len(game.history) <= before:
                return self._last_reply_text or "这一步下不了。"
            await self._send_board_message(event, game, "当前局面")
            if game.over:
                return f"这局结束了：{self._last_reply_text}。棋盘已发。"
        return "落子完成，棋盘已发。请自然接一句，不要重复坐标。"

    @filter.llm_tool(name="gomoku_board")
    async def gomoku_board_tool(self, event: AstrMessageEvent):
        """查看当前五子棋棋盘。"""
        game = self._game_for(event)
        if not game:
            return "现在没有对局。"
        await self._send_board_message(event, game, "当前局面")
        return "棋盘已发。"

    @filter.llm_tool(name="gomoku_undo")
    async def gomoku_undo_tool(self, event: AstrMessageEvent):
        """用户明确要求悔棋时调用。"""
        game = self._game_for(event)
        if not game or game.over:
            return "现在没有可以悔棋的对局。"
        if str(event.get_sender_id()) != game.human_id:
            return "这局不是你开的。"
        before = len(game.history)
        self._handle_undo(event, game)
        if len(game.history) < before:
            await self._send_board_message(event, game, "已悔棋")
            return "已悔棋，棋盘已发。"
        return self._last_reply_text or "现在不能悔棋。"

    @filter.llm_tool(name="gomoku_resign")
    async def gomoku_resign_tool(self, event: AstrMessageEvent):
        """用户明确认输时调用。"""
        game = self._game_for(event)
        if not game or game.over:
            return "现在没有进行中的对局。"
        if str(event.get_sender_id()) != game.human_id:
            return "这局不是你开的。"
        self._handle_resign(event, game)
        await self._send_board_message(event, game, "你认输了")
        return "已按认输处理，棋盘已发。"

    @filter.llm_tool(name="gomoku_status")
    async def gomoku_status_tool(self, event: AstrMessageEvent):
        """查看五子棋战绩、最近对局和自己下过的棋。"""
        return self._memory_facts(event, self._game_for(event))

    def _user_games(self, bid, uid, limit=30, since=None):
        if self.store is None:
            return []
        games = self.store.recent_games(
            limit=limit, mode="human", bid=bid, uid=uid, since=since,
        )
        if not games:
            # 平台 self_id 可能变化，用户 id 才是稳定身份
            games = self.store.recent_games(
                limit=limit, mode="human", uid=uid, since=since,
            )
        return games

    def _stats_reply(self, event):
        if self.store is None:
            return self._text_reply(event, "战绩还没记上，等这局下完再来问。")
        bid = str(event.get_self_id() or "default")
        uid = str(event.get_sender_id())
        record = self.store.get_record(bid, uid)
        games = self._user_games(bid, uid, limit=200)
        if not record and games:
            record = {
                "wins": sum(1 for row in games if row["winner"] == "her"),
                "losses": sum(1 for row in games if row["winner"] == "human"),
                "draws": sum(1 for row in games if row["winner"] == "draw"),
                "best_streak": 0,
            }
        lines = ["五子棋战绩"]
        if record:
            total = record["wins"] + record["losses"] + record["draws"]
        else:
            total = 0
        if total:
            lines.append(
                f"你和她下过{cn_num(total)}局："
                f"她赢{cn_num(record['wins'])}局、"
                f"你赢{cn_num(record['losses'])}局、"
                f"平{cn_num(record['draws'])}局。"
            )
            if record["best_streak"] >= 2:
                lines.append(f"她的最长连胜是{cn_num(record['best_streak'])}局。")
        else:
            lines.append("你们还没下过。想来的话说一句“来下五子棋”。")

        recent = games[:5]
        if recent:
            lines.append("最近几局：")
            for row in recent:
                result = (
                    "她赢" if row["winner"] == "her"
                    else "你赢" if row["winner"] == "human"
                    else "平局"
                )
                lines.append(
                    f"- {self._when(row['ended_at'])} {result}（{row['reason']}）"
                )

        solo = self.store.recent_games(limit=1, mode="solo")
        if solo:
            row = solo[0]
            result = (
                "赢了" if row["winner"] == "her"
                else "输了" if row["winner"] == "human"
                else "下平了"
            )
            lines.append(
                f"她自己最近一局：{self._when(row['ended_at'])}，"
                f"{result}（{row['reason']}）。"
            )
        return self._text_reply(event, "\n".join(lines))

    async def _api_stats(self):
        """战绩面板数据。"""
        if self.store is None:
            return {"status": "ok", "data": {}}
        games = self.store.recent_games(limit=30)
        records = [
            row for row in self.store.all_records()
            if not (row["bid"] == SOLO_BID and row["uid"] == SOLO_UID)
        ]
        now = datetime.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        solo_record = self.store.get_record(SOLO_BID, SOLO_UID) or {}
        logs = []
        try:
            files = sorted(self.data_dir.glob("solo_log_*.md"), reverse=True)[:3]
            for path in files:
                logs.append(
                    {
                        "name": path.name,
                        "content": path.read_text(encoding="utf-8")[-5000:],
                    }
                )
        except OSError:
            pass
        data = {
            "summary": {
                "human_games": sum(
                    row["wins"] + row["losses"] + row["draws"] for row in records
                ),
                "her_wins": sum(row["wins"] for row in records),
                "her_losses": sum(row["losses"] for row in records),
                "draws": sum(row["draws"] for row in records),
                "best_streak": max(
                    (row["best_streak"] for row in records), default=0,
                ),
                "solo_total": self.store.count_solo_between(0),
                "solo_today": self.store.count_solo_between(midnight),
                "solo_wins": solo_record.get("wins", 0),
                "solo_losses": solo_record.get("losses", 0),
                "solo_draws": solo_record.get("draws", 0),
                "last_solo": self.store.last_game_at("solo") or 0,
                "generated_at": time.time(),
            },
            "records": records,
            "games": games,
            "solo_logs": logs,
        }
        return {"status": "ok", "data": data}

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """三段式记忆：活动对局 → 24 小时战绩 → 默认会下棋。"""
        self._last_user_activity = time.time()
        try:
            game = self.games.get(event.unified_msg_origin)
            facts = self._memory_facts(event, game)
            marker_open = "[GOMOKU-MEMORY]"
            marker_close = "[/GOMOKU-MEMORY]"
            prompt = req.system_prompt or ""
            # 每次都刷新，避免第一轮注入后一直用旧记忆
            prompt = re.sub(
                r"\n*\[GOMOKU-MEMORY\][\s\S]*?(?:\[/GOMOKU-MEMORY\]|$)",
                "",
                prompt,
            ).strip()
            memory = (
                f"{marker_open} 你的五子棋记忆：{facts} "
                "这些都是你亲身经历的。别人问起下棋时，用第一人称自然地说，"
                "可以带一点自己的情绪，也可以顺势邀对方下一局；"
                "你就是下棋的人，不要否认自己下过棋或正在下棋，"
                "只用你自己的感受和记忆来说，不要解释背后怎么算的。"
                "只有当对方明确邀请你下棋或给出落子坐标时，才使用下棋工具；"
                "如果只是提到五子棋、介绍功能，不要自动开局。"
                f" {marker_close}"
            )
            memory = clean_line(memory)
            req.system_prompt = f"{prompt}\n\n{memory}" if prompt else memory
        except Exception as exc:
            logger.debug("注入棋局记忆失败: %s", exc)

    def _memory_facts(self, event, game):
        # 1. 有活动对局：只注入局面
        if game and not game.over and game.human_id == str(event.get_sender_id()):
            return self._active_memory(game)
        # 2. 24 小时内有过战绩：注入最近战绩
        parts = []
        human = self._recent_human_memory(event)
        if human:
            parts.append(human)
        solo = self._recent_solo_memory()
        if solo:
            parts.append(solo)
        if parts:
            return " ".join(parts) + " 你也会自己跟自己下棋，不用等对方。"
        # 3. 都没有
        return (
            "你会下五子棋，也喜欢下，现在没在对局。"
            "你也会自己跟自己下棋，不用等对方。"
        )

    def _active_memory(self, game):
        last = ""
        if game.last_move:
            who = "你" if game.history and game.history[-1][2] == AI else "对方"
            last = f"最近一手是{who}下的{coord_label(game.size, *game.last_move)}。"
        return (
            f"你现在正和对方下{game.size}路五子棋，你执白，已经走了"
            f"{len(game.history)}手。{last}现在轮到对方落子。"
        )

    def _recent_human_memory(self, event):
        if self.store is None:
            return ""
        bid = str(event.get_self_id() or "default")
        uid = str(event.get_sender_id())
        games = self._user_games(
            bid, uid, limit=30, since=time.time() - 86400,
        )
        if not games:
            # 再看久一点，避免昨天下的棋今天就完全忘了
            games = self._user_games(bid, uid, limit=30)
        if not games:
            return ""
        wins = sum(1 for row in games if row["winner"] == "her")
        losses = sum(1 for row in games if row["winner"] == "human")
        draws = sum(1 for row in games if row["winner"] == "draw")
        text = (
            f"你和他最近一天下过{cn_num(len(games))}局，"
            f"你赢{cn_num(wins)}局、输{cn_num(losses)}局"
        )
        if draws:
            text += f"、平{cn_num(draws)}局"
        latest = games[0]
        text += (
            f"；最近一局是{self._when(latest['ended_at'])}，"
            f"{self._result_phrase(latest['winner'], latest['reason'])}"
        )
        return text + "。"

    def _recent_solo_memory(self):
        if self.store is None:
            return ""
        games = self.store.recent_games(
            limit=30, mode="solo", since=time.time() - 86400,
        )
        if not games:
            return ""
        wins = sum(1 for row in games if row["winner"] == "her")
        losses = sum(1 for row in games if row["winner"] == "human")
        draws = sum(1 for row in games if row["winner"] == "draw")
        text = (
            f"你自己最近一天也下了{cn_num(len(games))}局，"
            f"赢{cn_num(wins)}、输{cn_num(losses)}"
        )
        if draws:
            text += f"、平{cn_num(draws)}"
        latest = games[0]
        text += (
            f"；最近一局是{self._when(latest['ended_at'])}，"
            f"{self._result_phrase(latest['winner'], latest['reason'])}"
        )
        return text + "。"

    def _when(self, timestamp):
        now = datetime.now()
        moment = datetime.fromtimestamp(timestamp)
        delta = max(0.0, time.time() - timestamp)
        if delta < 3600:
            return f"{max(1, int(delta // 60))}分钟前"
        if delta < 6 * 3600:
            return f"{int(delta // 3600)}小时前"
        if moment.date() == now.date():
            return f"今天 {moment:%H:%M}"
        if moment.date() == (now - timedelta(days=1)).date():
            return f"昨天 {moment:%H:%M}"
        return f"{moment.month}月{moment.day}日 {moment:%H:%M}"

    def _result_phrase(self, winner, reason):
        if winner == "her":
            if reason == "认输":
                return "对方认输，你赢了"
            if reason == "五连":
                return "你连成五子，赢了"
            return "你赢了"
        if winner == "human":
            if reason == "五连":
                return "对方连成五子，你输了"
            return "你输了"
        if reason == "超时":
            return "棋局超时，没下完"
        if reason == "平局":
            return "棋盘下满，平局"
        return "下成了平局"

    def _handle_chat(self, event, game, text, key):
        # 群聊里没 @ 机器人就不插嘴；私聊直接响应
        if not (event.is_private_chat() or event.is_at_or_wake_command):
            return None

        if game is None or game.over:
            if self._is_help_request(text):
                return self._help_reply(event)
            if not self._is_start_request(text):
                return None
            game = self._new_game(event)
            self.games[key] = game
            return self._image_reply(
                event, game, "新局开始", random.choice(START_LINES),
            )

        if str(event.get_sender_id()) != game.human_id:
            if any(word in text for word in ("棋盘", "看盘")):
                return self._image_reply(
                    event, game, "当前局面", random.choice(BOARD_LINES),
                )
            return None

        if any(word in text for word in ("重开", "重来", "再来一局", "重新开始")):
            new_game = self._new_game(event)
            self.games[key] = new_game
            return self._image_reply(
                event, new_game, "已重开", random.choice(RESTART_LINES),
            )
        if any(word in text for word in ("悔棋", "撤销")):
            return self._handle_undo(event, game)
        if any(word in text for word in ("认输", "投降", "不玩了", "不下了")):
            return self._handle_resign(event, game)
        if any(word in text for word in ("棋盘", "看盘")):
            return self._image_reply(
                event, game, "当前局面", random.choice(BOARD_LINES),
            )
        if self._is_help_request(text):
            return self._help_reply(event)

        point = extract_coord(text, game.size)
        if point is not None:
            return self._handle_move(event, game, point)

        if "五子棋" in text or "下棋" in text:
            return self._image_reply(
                event, game, "当前局面", "正下着呢，轮到你，报个坐标就行。",
            )
        return None

    def _is_start_request(self, text):
        if self._is_help_request(text):
            return False
        if "五子棋" in text or "下棋" in text:
            return True
        return any(
            word in text
            for word in ("来一局", "来盘棋", "玩一局", "玩盘棋", "陪我下", "陪我玩")
        )

    def _is_help_request(self, text):
        return any(
            word in text
            for word in ("怎么玩", "怎么下", "规则", "帮助", "教程", "说明")
        )

    # ---------- 具体动作 ----------

    def _new_game(self, event):
        size = self.size
        return Game(
            size=size,
            human_id=str(event.get_sender_id()),
            human_name=(event.get_sender_name() or "玩家").strip() or "玩家",
            board=[[EMPTY] * size for _ in range(size)],
            bid=str(event.get_self_id() or "default"),
            umo=str(event.unified_msg_origin or ""),
        )

    def _handle_move(self, event, game, point):
        if game.over:
            return self._image_reply(
                event, game, "本局已结束", "这局已经结束了，说声“重开”就来新的。",
            )
        if str(event.get_sender_id()) != game.human_id:
            return self._text_reply(
                event,
                "这局不是你开的，不能替你落子。想看就说“棋盘”。",
            )
        if point is None:
            last_column = COLUMN_LABELS[self.size - 1]
            return self._text_reply(
                event,
                f"坐标没看懂。用 H8、8,8 或 8 8 这种写法"
                f"（列 A–{last_column}，行 1–{self.size}）。",
            )

        row, col = point
        if game.board[row][col] != EMPTY:
            return self._text_reply(
                event, f"{coord_label(game.size, row, col)} 已经有棋子了，换一个位置。",
            )

        game.board[row][col] = HUMAN
        game.history.append((row, col, HUMAN))
        game.move_times.append(time.time())
        game.last_move = (row, col)
        game.updated_at = time.time()
        note = f"你下 {coord_label(game.size, row, col)}"

        if check_win(game.board, game.size, row, col, HUMAN):
            self._finish_game(game, "human", "五连", "你连成五子，赢了")
            return self._image_reply(
                event, game, note, random.choice(WIN_LINES),
            )

        if len(game.history) >= game.size * game.size:
            self._finish_game(game, "draw", "平局", "棋盘下满，平局")
            return self._image_reply(event, game, note, "棋盘下满了，平局。")

        ai_move = choose_move(game.board, game.size, self.difficulty)
        if ai_move is None:
            self._finish_game(game, "draw", "平局", "棋盘下满，平局")
            return self._image_reply(event, game, note, "棋盘下满了，平局。")

        ai_row, ai_col = ai_move
        game.board[ai_row][ai_col] = AI
        game.history.append((ai_row, ai_col, AI))
        game.move_times.append(time.time())
        game.last_move = (ai_row, ai_col)
        game.updated_at = time.time()
        note += f"，AI 下 {coord_label(game.size, ai_row, ai_col)}"

        if check_win(game.board, game.size, ai_row, ai_col, AI):
            self._finish_game(game, "her", "五连", "AI 连成五子，你输了")
            return self._image_reply(
                event, game, note, random.choice(LOSE_LINES),
            )

        if len(game.history) >= game.size * game.size:
            self._finish_game(game, "draw", "平局", "棋盘下满，平局")
            return self._image_reply(event, game, note, "棋盘下满了，平局。")

        return self._image_reply(
            event, game, note,
            random.choice(AI_MOVE_LINES).format(
                coord=coord_label(game.size, ai_row, ai_col),
            ),
        )

    def _handle_undo(self, event, game):
        if not self.allow_undo:
            return self._text_reply(event, "悔棋已经在设置里关掉了。")
        if game.over:
            return self._text_reply(event, "本局已经结束，不能悔棋。")
        if len(game.history) < 2:
            return self._text_reply(event, "还没有可以悔的棋。")

        for _ in range(2):
            row, col, _player = game.history.pop()
            game.board[row][col] = EMPTY
            if game.move_times:
                game.move_times.pop()
        game.last_move = (
            (game.history[-1][0], game.history[-1][1]) if game.history else None
        )
        game.updated_at = time.time()
        return self._image_reply(
            event, game, "已悔棋", random.choice(UNDO_LINES),
        )

    def _handle_resign(self, event, game):
        if game.over:
            return self._text_reply(event, "本局已经结束了。说声“重开”就来新的。")
        self._finish_game(game, "her", "认输", "你认输了")
        return self._image_reply(
            event, game, "你认输了", random.choice(RESIGN_LINES),
        )

    def _finish_game(self, game, winner, reason, end_reason):
        """结束并落盘一局，winner 取 her / human / draw。"""
        if game.recorded:
            game.over = True
            game.end_reason = end_reason
            return
        game.recorded = True
        game.over = True
        game.winner = {"human": HUMAN, "her": AI, "draw": 3}.get(winner, 3)
        game.end_reason = end_reason
        game.updated_at = time.time()
        if self.store is None:
            return
        moves = []
        for index, (row, col, player) in enumerate(game.history):
            at = (
                game.move_times[index]
                if index < len(game.move_times)
                else game.started_at
            )
            moves.append(
                {
                    "player": "her" if player == AI else "human",
                    "row": row,
                    "col": col,
                    "coord": coord_label(game.size, row, col),
                    "at": at,
                }
            )
        try:
            self.store.save_game(
                game.game_id,
                game.bid,
                game.human_id,
                "human",
                moves,
                winner,
                reason,
                game.started_at,
                time.time(),
            )
            self.store.record_result(game.bid, game.human_id, winner)
        except Exception:
            logger.exception("保存对局失败")
        try:
            asyncio.create_task(
                self._remember_game(game, winner, reason, len(game.history))
            )
        except RuntimeError:
            pass

    async def _remember_game(self, game, winner, reason, move_count):
        """把这一局写进长期记忆，不再只依赖每轮注入。"""
        context = getattr(self, "context", None)
        if context is None:
            return
        if reason == "超时":
            outcome = "下到一半超时了"
        elif winner == "her":
            outcome = "我赢了"
        elif winner == "human":
            outcome = "我输了"
        else:
            outcome = "下平了"
        name = game.human_name or "对方"
        content = (
            f"今天我和{name}下了一局五子棋，下了{move_count}手，"
            f"{outcome}（{reason}）。"
        )
        try:
            metas = context.get_all_stars()
        except Exception:
            return
        for meta in metas or []:
            if getattr(meta, "root_dir_name", "") != "astrbot_plugin_livingmemory":
                continue
            star = getattr(meta, "star_cls", None)
            engine = getattr(
                getattr(star, "initializer", None), "memory_engine", None,
            )
            if engine is None or not hasattr(engine, "add_memory"):
                return
            try:
                await engine.add_memory(
                    content=content,
                    session_id=game.umo or "gomoku",
                    importance=0.6,
                    metadata={
                        "source": "gomoku",
                        "game_id": game.game_id,
                        "result": winner,
                    },
                )
                logger.info("人机对局已写入长期记忆")
            except Exception:
                logger.exception("写入五子棋长期记忆失败")
            return

    def has_active_game(self):
        return any(not game.over for game in self.games.values())

    # ---------- 输出与工具 ----------

    def _status(self, game, note=""):
        if game.over:
            head = game.end_reason or "本局已结束"
        else:
            head = f"第 {len(game.history) + 1} 手，轮到你"
        if game.last_move:
            head += " · 最后 " + coord_label(game.size, *game.last_move)
        return f"{note} · {head}" if note else head

    def _image_reply(self, event, game, note="", text=""):
        path = self._render_path(event.unified_msg_origin)
        try:
            render_board(game, clean_line(self._status(game, note)), path)
        except Exception as exc:
            logger.exception("棋盘渲染失败")
            return self._text_reply(event, f"棋盘渲染失败：{exc}")

        result = event.make_result()
        if text:
            result.message(clean_line(text))
        result.file_image(path.resolve().as_posix())
        result.stop_event()
        self._last_reply_text = clean_line(text)
        return result

    def _text_reply(self, event, text):
        self._last_reply_text = clean_line(text)
        return event.plain_result(clean_line(text)).stop_event()

    def _help_reply(self, event):
        return self._text_reply(event, self._help_text())

    def _help_text(self):
        last_column = COLUMN_LABELS[self.size - 1]
        return clean_line(
            "五子棋（人机）\n"
            "直接跟我说“陪我下一局五子棋”，我会判断要不要开局，你执黑先手。\n"
            "也可以发 /五子棋 开始，或直接说坐标。\n"
            "落子：H8、8,8、8 8，或者“我下 H8”\n"
            "悔棋：说“悔棋”\n"
            "认输：说“认输”或“不玩了”\n"
            "看盘：说“棋盘”\n"
            "重开：说“重开”\n"
            "战绩：/战绩；问我“最近下棋了吗”也行\n"
            "我会自己在后台跟自己下棋，不用你陪着也能下。\n"
            f"棋盘 {self.size} 路，列 A–{last_column}，行 1–{self.size}。"
        )

    def _render_path(self, key):
        digest = hashlib.md5(key.encode("utf-8")).hexdigest()
        return self.board_dir / f"{digest}.png"

    def _purge_expired(self):
        if self.idle_timeout <= 0:
            return
        now = time.time()
        expired = [
            key for key, game in self.games.items()
            if now - game.updated_at > self.idle_timeout
        ]
        for key in expired:
            game = self.games.get(key)
            if game and not game.over:
                self._finish_game(game, "draw", "超时", "太久没下，棋局超时了")
            self.games.pop(key, None)
            try:
                self._render_path(key).unlink(missing_ok=True)
            except OSError:
                pass

    async def terminate(self):
        """卸载/停用时停掉自主对弈，清掉内存棋局和棋盘图片。"""
        if self._solo_runner is not None:
            await self._solo_runner.stop()
            self._solo_runner = None
        self.games.clear()
        for path in self.board_dir.glob("*.png"):
            try:
                path.unlink()
            except OSError:
                pass
