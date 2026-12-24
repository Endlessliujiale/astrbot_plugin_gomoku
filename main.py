# -*- coding: utf-8 -*-
"""五子棋（人机）— AstrBot 4.x

对话式触发，不需要记指令：
    “来下五子棋吗” / “陪我玩一局五子棋”  → 自动开局，回复棋盘
    “H8” / “我下 H8” / “8,8”              → 落子
    “悔棋” / “认输” / “不玩了” / “重开” / “棋盘”

实现要点：
- 每个群/私聊一局，状态只存在内存里，AstrBot 重启后清空
- 人机对局里她（白棋）的每一手都由 LLM 自己看棋盘决定，通过 gomoku_ai_move
  工具落子；函数只校验坐标、判胜负、渲染棋盘，绝不替她选点
- 棋盘用 Pillow 画成图片，避免 QQ 等平台文本表格错位
- 对局写入 sqlite（games / records），结束、认输、超时都会落盘
- 后台自主对弈：她独处时自己跟自己下一局，每一手同样由模型看盘选点，
  只记录结果，不发消息
- 每次 LLM 请求把“她自己下过的棋”写进 system prompt，供人格回忆
"""

import asyncio
import hashlib
import json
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
    handicap: int = 0  # 让子：开局用户先连下这么多手，AI 不动
    undo_used: bool = False  # 本局是否已经悔过棋（每局只许一次）
    extra_turns: int = 0  # 局中“让一手”：还欠用户几次连下
    skip_ai_once: bool = False  # 这一手之后跳过 AI 应手（让手生效中）
    grants_used: int = 0  # 本局已经放过几次水（她自己决定，最多 3 次）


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


def turn_of(game):
    """人执黑先手；让子阶段用户先连下，局中让手时也继续归用户。"""
    if handicap_left(game) > 0:
        return HUMAN
    if not game.history:
        return HUMAN
    last = game.history[-1][2]
    if last == HUMAN and getattr(game, "skip_ai_once", False):
        return HUMAN
    return AI if last == HUMAN else HUMAN


def human_stones(game):
    return sum(1 for _row, _col, player in game.history if player == HUMAN)


def handicap_left(game):
    """开局让子还剩几手归用户（开局最多 4，之后不再追加）。"""
    try:
        handicap = max(0, min(4, int(getattr(game, "handicap", 0) or 0)))
    except (TypeError, ValueError):
        handicap = 0
    return max(0, handicap - human_stones(game))


def board_text_from(board, size):
    """把局面画成纯文本给 LLM 看，落点完全由它自己判断。"""
    symbols = {EMPTY: "·", HUMAN: "●", AI: "○"}
    lines = ["    " + " ".join(COLUMN_LABELS[index] for index in range(size))]
    for row in range(size):
        cells = " ".join(
            symbols.get(board[row][col], "·") for col in range(size)
        )
        lines.append(f"{row + 1:>2}  {cells}")
    return "\n".join(lines)


def board_text(game):
    return board_text_from(game.board, game.size)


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
    "所有落子都由模型自己看棋盘决定的人机五子棋，支持后台自战、战绩落盘和长期记忆",
    "1.5.0",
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
                pick_move=self.llm_pick_move,
                check_win=check_win,
                coord_label=coord_label,
                initial_delay=self.solo_initial_delay,
                chance=self.solo_probability,
                daily_limit=self.solo_daily_limit,
                state_path=self.solo_state_path or None,
            )
        self._solo_runner.start()

    async def llm_pick_move(self, board, player, size):
        """后台自战也由模型自己看盘选点；拿不到合法落点就跳过，不退回本地棋力。"""
        context = getattr(self, "context", None)
        if context is None:
            return None
        try:
            provider = context.get_using_provider()
        except Exception:
            logger.exception("自战获取对话模型失败")
            return None
        if provider is None:
            logger.info("没有可用的对话模型，跳过这次自战")
            return None
        side = "黑" if player == BLACK else "白"
        prompt = (
            f"你在自己跟自己下{size}路五子棋，这一手你执{side}。\n"
            "当前棋盘（●=黑子，○=白子，·=空位；左侧是行号，顶部是列标）：\n"
            f"{board_text_from(board, size)}\n"
            "只回复你要落子的坐标，例如 H8，不要解释，不要加标点。"
        )
        for _ in range(2):
            try:
                response = await provider.text_chat(
                    prompt=prompt,
                    session_id=uuid.uuid4().hex,
                    system_prompt="你在独自下五子棋。只输出一个坐标。",
                    persist=False,
                )
            except Exception:
                logger.exception("自战请求模型失败")
                return None
            text = getattr(response, "completion_text", "") or ""
            point = extract_coord(text, size)
            if point is not None and board[point[0]][point[1]] == EMPTY:
                return point
            logger.info("自战模型给出无效落点：%s", text[:80])
        return None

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
        path = self._render_path(event.unified_msg_origin, unique=True)
        render_board(game, clean_line(self._status(game, note)), path)
        parts = []
        if text:
            parts.append(Comp.Plain(clean_line(text)))
        parts.append(Comp.Image(file=path.resolve().as_posix()))
        try:
            await event.send(MessageChain(parts))
        except Exception:
            logger.exception("棋盘图片发送失败")
        self._prune_boards()

    @filter.llm_tool(name="gomoku_start")
    async def gomoku_start_tool(self, event: AstrMessageEvent, handicap: int = 0):
        """开始一局五子棋。只有用户明确邀请你下棋时才调用；如果只是提到五子棋、介绍功能，不要调用。

        Args:
            handicap(int): 让子数 0-4，默认 0。用户要求让先、让子时传，用户会先连下这么多手，你不用落子
        """
        key = event.unified_msg_origin
        try:
            handicap = max(0, min(4, int(handicap or 0)))
        except (TypeError, ValueError):
            handicap = 0
        async with self.lock:
            self._purge_expired()
            game = self.games.get(key)
            if game and not game.over:
                await self._send_board_message(event, game, "当前局面")
                return "已经有一局，棋盘已发。用你自己的话告诉对方先下完这局。"
            game = self._new_game(event, handicap=handicap)
            self.games[key] = game
            await self._send_board_message(event, game, "新局开始")
        if handicap:
            return (
                f"新局已开始，棋盘已发。用户执黑，让 {handicap} 子："
                f"用户先连下 {handicap} 手，这 {handicap} 手你都不要落子，"
                "等让子下完才轮到你。用你自己的话开场，不要重复规则。"
            )
        return "新局已开始，棋盘已发。用户执黑先手。用你自己的话开场，不要重复规则。"

    @filter.llm_tool(name="gomoku_let_user_move")
    async def gomoku_let_user_move_tool(self, event: AstrMessageEvent, count: int = 1):
        """你决定放水时调用：让用户多连下几手，你隔一手才应，顺便可以嘲讽他。

        这是你自己的决定，不需要他开口：你觉得自己领先太多、心情不错想逗他，
        或者他刚被你压得没脾气，都可以主动让一手；不想让就完全不调用。
        让子阶段不要调用（那会儿本来就是他在连下）。每局最多让 2 次，
        让完记得用你自己的语气说一句风凉话，别解释机制。

        Args:
            count(int): 让几手，1-2，默认 1
        """
        key = event.unified_msg_origin
        async with self.lock:
            game = self.games.get(key)
            if not game or game.over:
                return "现在没有进行中的对局。"
            if str(event.get_sender_id()) != game.human_id:
                return "这局不是你开的，不能替他加让手。"
            if game.grants_used >= 2:
                return (
                    "这局已经让过他两次了，够意思了，剩下的认真下。"
                    "别解释这条限制，用你自己的话说一句就行。"
                )
            note = self._grant_extra_turns(game, count)
            await self._send_board_message(event, game, "让手中")
        return note + "棋盘已发。用你自己的话嘲讽他一句，不要解释机制。"

    @filter.llm_tool(name="gomoku_move")
    async def gomoku_move_tool(self, event: AstrMessageEvent, coord: str):
        """替用户在他自己的回合落黑子。用户给出坐标时才调用。落子后你必须立刻调用 gomoku_ai_move，自己看棋盘决定你的白棋下在哪。

        Args:
            coord(string): 用户要下的坐标，例如 H8、8,8 或 8 8
        """
        key = event.unified_msg_origin
        async with self.lock:
            game = self.games.get(key)
            if not game or game.over:
                return "现在没有进行中的对局。"
            if str(event.get_sender_id()) != game.human_id:
                return "这局不是你开的，不能替他落子。"
            if turn_of(game) != HUMAN:
                return (
                    "现在轮到你（白棋）落子，不是用户的回合。"
                    "请先调用 gomoku_ai_move，自己看棋盘选一个空位。"
                )
            point = extract_coord(coord, game.size)
            if point is None:
                return "坐标没看懂，让用户用 H8、8,8 或 8 8 这种写法。"
            where = coord_label(game.size, *point)
            status = self._place_stone(game, point, HUMAN)
            if status == "invalid":
                return f"{where} 已经有棋子，请让用户换一个位置。"
            if status == "win":
                self._finish_game(game, "human", "五连", "你连成五子，赢了")
                await self._send_board_message(event, game, f"用户下 {where}")
                return (
                    f"用户在 {where} 连成五子，这局结束了，不要调用 gomoku_ai_move。"
                    "棋盘已发。"
                )
            if status == "draw":
                self._finish_game(game, "draw", "平局", "棋盘下满，平局")
                await self._send_board_message(event, game, f"用户下 {where}")
                return "用户在落子后棋盘下满，这局平局，不要调用 gomoku_ai_move。"
            if turn_of(game) == HUMAN:
                left = handicap_left(game)
                if left > 0:
                    return (
                        f"用户（黑）下在 {where}。这是让子局，用户还要连下 "
                        f"{left} 手，你不用落子，等用户继续报坐标。\n"
                        f"当前棋盘：\n{board_text(game)}"
                    )
                return (
                    f"用户（黑）下在 {where}。这一手之后还让着他，用户接着再下一手，"
                    "你不用落子，等他报下一个坐标；等他下完这一手才轮到你。\n"
                    f"当前棋盘：\n{board_text(game)}"
                )
            return (
                f"用户（黑）下在 {where}。现在轮到你（白）。\n"
                "当前棋盘（●=用户黑子，○=你的白子，·=空位；左侧是行号，顶部是列标）：\n"
                f"{board_text(game)}\n"
                "你自己看棋盘决定落点：能连五就连五，否则先堵对方的四连、活三。"
                "决定后立刻调用 gomoku_ai_move，把你选的坐标作为 coord 传进去，"
                "那颗白子就会真的落到盘上，也会画进棋盘图里。"
                "落点必须由你判断，不要只在回复文字里说坐标却不去落子。"
                "盘面是给你自己判断用的，不要整盘复述给用户。"
            )

    @filter.llm_tool(name="gomoku_ai_move")
    async def gomoku_ai_move_tool(self, event: AstrMessageEvent, coord: str):
        """轮到你（白棋）落子时调用。落哪里完全由你自己看棋盘决定，这里只负责把你报的坐标放到盘上。

        Args:
            coord(string): 你决定落子的坐标，例如 H8、8,8 或 8 8
        """
        key = event.unified_msg_origin
        async with self.lock:
            game = self.games.get(key)
            if not game or game.over:
                return "现在没有进行中的对局。"
            if turn_of(game) != AI:
                return "现在不是你的回合（用户还在下让手），等用户落子。"
            point = extract_coord(coord, game.size)
            if point is None:
                return (
                    "这个坐标没看懂，请换成 H8、8,8 或 8 8 的写法重新调用。\n"
                    f"当前棋盘：\n{board_text(game)}"
                )
            where = coord_label(game.size, *point)
            status = self._place_stone(game, point, AI)
            if status == "invalid":
                return (
                    f"{where} 已经有棋子，换一个空位重新调用。\n"
                    f"当前棋盘：\n{board_text(game)}"
                )
            if status == "win":
                self._finish_game(game, "her", "五连", "AI 连成五子，你输了")
                await self._send_board_message(event, game, f"你下 {where}")
                return (
                    f"你这手落在 {where}，连成五子，这局你赢了。棋盘已经发出去。"
                    f"用你自己的话说一句收尾，可以得意一点，嘲讽他两句也行，"
                    f"提坐标只能提 {where}，不要说是别人替你下的。"
                )
            if status == "draw":
                self._finish_game(game, "draw", "平局", "棋盘下满，平局")
                await self._send_board_message(event, game, f"你下 {where}")
                return (
                    f"你这手落在 {where}，棋盘下满，平局。棋盘已经发出去。"
                    "用你自己的话说一句收尾。"
                )
            await self._send_board_message(event, game, f"你下 {where}")
            return (
                f"你这手落在 {where}，棋盘已经发出去。"
                f"这一手是你自己看盘选定的。现在用你自己的话回一句，"
                f"如果提坐标只能提 {where}，不要编别的落点，"
                "也不要说成是别人替你下的。"
                "如果你觉得这盘赢面很大，或者心情好想逗他，可以顺口嘲讽一句，"
                "也可以自己决定要不要放他一两手（gomoku_let_user_move）；不想让就不让。"
            )

    @filter.llm_tool(name="gomoku_board")
    async def gomoku_board_tool(self, event: AstrMessageEvent):
        """查看当前五子棋棋盘。"""
        game = self._game_for(event)
        if not game:
            return "现在没有对局。"
        await self._send_board_message(event, game, "当前局面")
        if turn_of(game) == AI:
            return (
                "棋盘已发，图上的局面就是真实局面。"
                "现在轮到你落子，你自己选点，调用 gomoku_ai_move 把坐标落到盘上。"
            )
        if handicap_left(game) == 0 and game.skip_ai_once:
            return "棋盘已发。现在是用户的让手回合，他还能再下一手，你先别落子。"
        return "棋盘已发，图上的局面就是真实局面。现在轮到用户落子。"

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
            body = self._body_hint()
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
                "可以带一点自己的情绪，也可以顺势邀对方下一局。"
                "棋盘上的白棋全是你自己看盘面挑的落点：你报出坐标，那颗子就真的落到盘上、"
                "也真的画进棋盘图里。不是别人替你选点，也不是别人替你下。"
                "不要说自己没碰过棋盘，不要说落点是别处给的。"
                "别人问是谁在下，就说是你自己在下。"
                "绝对不要对用户提函数、插件、程序、代码、工具、算法这些词，"
                "也不要解释落子是怎么被执行的。"
                "要不要放水完全由你自己决定：你领先很多、心情好、想逗他玩的时候，"
                "可以在正常对局里主动调用 gomoku_let_user_move 让他多连下一两手，再顺口嘲讽他；"
                "让子阶段不要调用，那会儿本来就是他在连下。"
                "你不想让、想认真赢、或者他惹你不高兴，就一步不让，也不用跟他解释。"
                "每局最多让两次，让了就别拿这个当输棋的借口。"
                + (f"你现在的身体状态：{body}。" if body else "")
                + " 只有当对方明确邀请你下棋或给出落子坐标时，才去落子或开局；"
                "如果只是提到五子棋、介绍功能，不要自动开局。"
                "但如果记忆里写着“现在轮到你落子”，无论对方这句话有没有提棋，"
                "都先调用 gomoku_ai_move 把你这手落下去，落点自己选。"
                f" {marker_close}"
            )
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
        head = (
            f"你现在正和对方下{game.size}路五子棋，你执白，已经走了"
            f"{len(game.history)}手。{last}"
        )
        if turn_of(game) == AI:
            return (
                f"{head}现在轮到你落子。当前棋盘（●=对方黑子，○=你的白子，"
                f"·=空位；左侧是行号，顶部是列标）：\n{board_text(game)}\n"
                "你自己挑一个空位，把坐标交给 gomoku_ai_move 落到盘上，落点完全由你决定。"
                "这一步是你亲手下的，别说是别人替你走的。"
                "盘面是给你自己判断用的，不要整盘复述给用户。"
            )
        return f"{head}现在轮到对方落子，你先不要动。"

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
        if any(
            word in text
            for word in ("取消让子", "不用让了", "别让了", "不让你让", "正常下")
        ):
            note = self._cancel_handicap(game)
            return self._image_reply(event, game, "让子已取消", note)
        if any(word in text for word in ("让一手", "让我一手", "再让我", "多让我")):
            before = game.grants_used
            note = self._grant_extra_turns(game, 1)
            if game.grants_used == before:
                return self._image_reply(event, game, "当前局面", note)
            return self._image_reply(event, game, "让手中", note)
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
            # 落子一律走 LLM 工具，由她自己看棋盘走，命令入口不替她落子
            if turn_of(game) == AI:
                return self._text_reply(
                    event, "正等我想这手。直接跟我说话就行，我看一眼棋盘就走。",
                )
            return self._text_reply(
                event, "落子直接发坐标跟我说就行，不用带 /五子棋，我会自己看棋盘走。",
            )

        if "五子棋" in text or "下棋" in text:
            note = "轮到你，报个坐标就行。" if turn_of(game) == HUMAN else "正等我想这手。"
            return self._image_reply(event, game, "当前局面", note)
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

    def _new_game(self, event, handicap=0):
        size = self.size
        try:
            handicap = max(0, min(4, int(handicap or 0)))
        except (TypeError, ValueError):
            handicap = 0
        return Game(
            size=size,
            human_id=str(event.get_sender_id()),
            human_name=(event.get_sender_name() or "玩家").strip() or "玩家",
            board=[[EMPTY] * size for _ in range(size)],
            bid=str(event.get_self_id() or "default"),
            umo=str(event.unified_msg_origin or ""),
            handicap=handicap,
        )

    def _place_stone(self, game, point, player):
        """只落一颗子；返回 win / draw / ok / invalid，不替任何一方选点。"""
        row, col = point
        if not in_bounds(row, col, game.size) or game.board[row][col] != EMPTY:
            return "invalid"
        game.board[row][col] = player
        game.history.append((row, col, player))
        game.move_times.append(time.time())
        game.last_move = (row, col)
        game.updated_at = time.time()
        if player == HUMAN:
            # 局中让手：这一手之后还欠用户一手，就先跳过 AI 的应手
            if game.extra_turns > 0:
                game.extra_turns -= 1
                game.skip_ai_once = True
            elif game.skip_ai_once:
                game.skip_ai_once = False
        if check_win(game.board, game.size, row, col, player):
            return "win"
        if len(game.history) >= game.size * game.size:
            return "draw"
        return "ok"

    def _grant_extra_turns(self, game, count=1):
        """局中让手：让他接下来多连下 count 手，AI 隔一手才应。

        让子阶段本来就是用户连下，不再往里加让子数——以前那样加会把
        「还要下几手」越堆越多，用户永远下不完。
        """
        if handicap_left(game) > 0:
            return (
                f"现在是让子阶段，用户本来还要连下 {handicap_left(game)} 手，"
                "不用再让，你等他下完。"
            )
        if game.grants_used >= 2:
            return "这局已经让过他两次了，够意思了，剩下的认真下。"
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 1
        count = max(1, min(2, count))
        game.grants_used += 1
        game.updated_at = time.time()
        game.extra_turns = min(3, game.extra_turns + count)
        return (
            f"让了他 {count} 手：他接下来可以连下 {count + 1} 手，"
            "这期间你都不要落子，等让手用完再轮到你应手。"
        )

    def _cancel_handicap(self, game):
        """把还没下完的让子和让手一次性取消，回合立刻回到正常。"""
        game.handicap = min(human_stones(game), 4)
        game.extra_turns = 0
        game.skip_ai_once = False
        game.updated_at = time.time()
        if turn_of(game) == AI:
            return "好，剩下的让子取消，现在轮到我应手。"
        return "好，剩下的让子取消，正常下。"

    def _body_hint(self):
        """她此刻的身体状态，用来判断有没有心情放水（读不到就当没有）。"""
        now = time.time()
        cached = getattr(self, "_body_cache", None)
        if cached and now - cached[0] < 60:
            return cached[1]
        text = ""
        try:
            base = Path(StarTools.get_data_dir(PLUGIN_NAME)).parent
            candidates = [
                base / "humanoid_core" / "state.json",
                base / "astrbot_plugin_humanoid_core" / "state.json",
            ]
            path = next((p for p in candidates if p.is_file()), candidates[0])
            state = json.loads(path.read_text(encoding="utf-8"))

            def find_soma(obj):
                if isinstance(obj, dict):
                    if isinstance(obj.get("soma"), dict):
                        return obj
                    for value in obj.values():
                        found = find_soma(value)
                        if found is not None:
                            return found
                elif isinstance(obj, list):
                    for item in obj:
                        found = find_soma(item)
                        if found is not None:
                            return found
                return None

            role = find_soma(state)
            if role:
                soma = role.get("soma") or {}
                parts = ["困得不行" if soma.get("sleep_state") == "asleep" else "醒着"]
                hunger = soma.get("hunger")
                if isinstance(hunger, (int, float)):
                    if hunger > 70:
                        parts.append("很饿")
                    elif hunger > 50:
                        parts.append("有点饿")
                    else:
                        parts.append("肚子不饿")
                discomfort = soma.get("discomfort")
                if isinstance(discomfort, (int, float)) and discomfort > 45:
                    parts.append("身上不太舒服")
                energy = role.get("energy")
                if isinstance(energy, (int, float)) and energy < 30:
                    parts.append("体力不太够")
                text = "、".join(parts)
        except (OSError, ValueError, TypeError):
            text = ""
        self._body_cache = (now, text)
        return text

    def _handle_undo(self, event, game):
        if not self.allow_undo:
            return self._text_reply(event, "悔棋已经在设置里关掉了。")
        if game.over:
            return self._text_reply(event, "本局已经结束，不能悔棋。")
        if game.undo_used:
            return self._text_reply(
                event, "这局已经悔过一次了，一局只能悔一次。要重新摆就说“重开”。"
            )
        if not game.history:
            return self._text_reply(event, "还没有可以悔的棋。")

        # 一直退到又轮到用户落子：她在等 → 撤她一手和用户一手，
        # 等她在想 → 只撤用户这一手；让子阶段就逐步退用户的子。
        steps = 0
        while game.history and steps < 2:
            row, col, _player = game.history.pop()
            game.board[row][col] = EMPTY
            if game.move_times:
                game.move_times.pop()
            steps += 1
            if turn_of(game) == HUMAN:
                break
        game.last_move = (
            (game.history[-1][0], game.history[-1][1]) if game.history else None
        )
        game.updated_at = time.time()
        game.skip_ai_once = False
        game.undo_used = True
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
            who = "轮到我" if turn_of(game) == AI else "轮到你"
            head = f"第 {len(game.history) + 1} 手，{who}"
            left = handicap_left(game)
            if left:
                head += f" · 让子还剩 {left} 手"
            elif game.extra_turns or game.skip_ai_once:
                head += " · 让手中"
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
            "让子：开局时说“让我四子”，你先连下 4 手，我第 5 手才动（0-4）\n"
            "让一手：局中说“让一手”，你连下两手，我隔一手才应\n"
            "悔棋：说“悔棋”，一局只能悔一次\n"
            "认输：说“认输”或“不玩了”\n"
            "看盘：说“棋盘”\n"
            "重开：说“重开”\n"
            "战绩：/战绩；问我“最近下棋了吗”也行\n"
            "我会自己在后台跟自己下棋，不用你陪着也能下。\n"
            f"棋盘 {self.size} 路，列 A–{last_column}，行 1–{self.size}。"
        )

    def _render_path(self, key, unique=False):
        digest = hashlib.md5(key.encode("utf-8")).hexdigest()
        if unique:
            # 唯一文件名：平台/客户端按文件名缓存时，固定名会导致棋盘图不刷新
            return self.board_dir / f"{digest}_{int(time.time())}_{uuid.uuid4().hex[:6]}.png"
        return self.board_dir / f"{digest}.png"

    def _prune_boards(self, keep=40):
        """只留最近渲染的若干张棋盘图，避免目录无限膨胀。"""
        try:
            files = sorted(
                self.board_dir.glob("*.png"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for path in files[keep:]:
            try:
                path.unlink()
            except OSError:
                pass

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
                digest = hashlib.md5(key.encode("utf-8")).hexdigest()
                for stale in self.board_dir.glob(f"{digest}*.png"):
                    stale.unlink(missing_ok=True)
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
