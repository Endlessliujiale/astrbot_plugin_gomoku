const COLUMNS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";

const state = {
  data: null,
  loading: false,
};

function bridge() {
  return window.AstrBotPluginView || window.AstrBotPluginPage || null;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForBridge() {
  for (let i = 0; i < 120; i += 1) {
    if (bridge()) return bridge();
    await sleep(50);
  }
  throw new Error("页面接口没有就绪");
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function fmtTime(timestamp, withSeconds = false) {
  if (!timestamp) return "—";
  const date = new Date(Number(timestamp) * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const now = new Date();
  const sameDay = date.toDateString() === now.toDateString();
  const time = date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: withSeconds ? "2-digit" : undefined,
  });
  if (sameDay) return `今天 ${time}`;
  return `${date.getMonth() + 1}月${date.getDate()}日 ${time}`;
}

function resultLabel(winner) {
  if (winner === "her") return { text: "她赢", cls: "win" };
  if (winner === "human") return { text: "对方赢", cls: "lose" };
  return { text: "平局", cls: "draw" };
}

function modeLabel(mode) {
  return mode === "solo" ? "自战" : "对局";
}

function coordText(move) {
  if (Array.isArray(move)) {
    return `${COLUMNS[move[1]] || "?"}${Number(move[0]) + 1}`;
  }
  if (move.coord) return move.coord;
  if (typeof move.col === "number" && typeof move.row === "number") {
    return `${COLUMNS[move.col] || "?"}${move.row + 1}`;
  }
  return "?";
}

function playerText(move, mode) {
  if (Array.isArray(move)) {
    if (mode === "solo") return move[2] === 1 ? "她" : "对手";
    return move[2] === 2 ? "她" : "你";
  }
  if (move.player === "her") return "她";
  if (move.player === "human") return "你";
  if (move.player === "opponent") return "对手";
  return "?";
}

function moveRow(move, index, mode) {
  const at = Array.isArray(move) ? null : move.at;
  return `
    <li class="move">
      <span class="move-no">${index + 1}</span>
      <span class="move-who">${escapeHtml(playerText(move, mode))}</span>
      <span class="move-coord">${escapeHtml(coordText(move))}</span>
      <span class="move-time">${at ? escapeHtml(fmtTime(at, true)) : ""}</span>
    </li>`;
}

function renderCards(summary) {
  const cards = [
    ["人机对局", summary.human_games || 0, "全部用户"],
    ["她的胜场", summary.her_wins || 0, "对用户"],
    ["她的败场", summary.her_losses || 0, "对用户"],
    ["平局", summary.draws || 0, "对用户"],
    ["今日自战", summary.solo_today || 0, `累计 ${summary.solo_total || 0} 局`],
    ["最长连胜", summary.best_streak || 0, "对用户"],
  ];
  document.getElementById("cards").innerHTML = cards
    .map(
      ([label, value, hint]) => `
      <article class="card">
        <span class="card-label">${escapeHtml(label)}</span>
        <strong class="card-value">${escapeHtml(value)}</strong>
        <span class="card-hint">${escapeHtml(hint)}</span>
      </article>`
    )
    .join("");
}

function renderGames(games) {
  const container = document.getElementById("games");
  document.getElementById("game-count").textContent = games.length
    ? `最近 ${games.length} 局`
    : "";
  if (!games.length) {
    container.innerHTML = '<p class="empty">还没有对局记录</p>';
    return;
  }
  container.innerHTML = games
    .map((game) => {
      const result = resultLabel(game.winner);
      const moves = Array.isArray(game.moves) ? game.moves : [];
      return `
        <article class="game">
          <div class="game-head">
            <div class="game-title">
              <span class="badge ${game.mode === "solo" ? "solo" : "human"}">${escapeHtml(modeLabel(game.mode))}</span>
              <span class="game-time">${escapeHtml(fmtTime(game.ended_at))}</span>
            </div>
            <span class="badge result ${result.cls}">${escapeHtml(result.text)}</span>
          </div>
          <div class="game-meta">
            <span>${escapeHtml(game.reason || "—")}</span>
            <span>${moves.length} 手</span>
            <span>${escapeHtml(game.uid === "self" ? "她自己" : game.uid || "—")}</span>
          </div>
          <details class="moves">
            <summary>查看落子记录</summary>
            <ol>${moves.map((move, index) => moveRow(move, index, game.mode)).join("")}</ol>
          </details>
        </article>`;
    })
    .join("");
}

function renderRecords(records) {
  const tbody = document.querySelector("#records tbody");
  if (!records.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty">暂无记录</td></tr>';
    return;
  }
  tbody.innerHTML = records
    .map(
      (row) => `
      <tr>
        <td class="mono">${escapeHtml(row.bid || "—")}</td>
        <td class="mono">${escapeHtml(row.uid || "—")}</td>
        <td>${escapeHtml(row.wins ?? 0)}</td>
        <td>${escapeHtml(row.losses ?? 0)}</td>
        <td>${escapeHtml(row.draws ?? 0)}</td>
        <td>${escapeHtml(row.current_streak ?? 0)} / ${escapeHtml(row.best_streak ?? 0)}</td>
      </tr>`
    )
    .join("");
}

function renderLogs(logs) {
  const container = document.getElementById("logs");
  if (!logs.length) {
    container.innerHTML = '<p class="empty">还没有自战记录</p>';
    return;
  }
  container.innerHTML = logs
    .map(
      (log) => `
      <details class="log" open>
        <summary>${escapeHtml(log.name || "自战日志")}</summary>
        <pre>${escapeHtml(log.content || "")}</pre>
      </details>`
    )
    .join("");
}

async function load() {
  if (state.loading) return;
  state.loading = true;
  const subtitle = document.getElementById("subtitle");
  subtitle.textContent = "正在读取棋局记录…";
  try {
    const api = await waitForBridge();
    const response = await api.apiGet("stats");
    const data = response?.data ?? response ?? {};
    state.data = data;
    const summary = data.summary || {};
    renderCards(summary);
    renderGames(Array.isArray(data.games) ? data.games : []);
    renderRecords(Array.isArray(data.records) ? data.records : []);
    renderLogs(Array.isArray(data.solo_logs) ? data.solo_logs : []);
    subtitle.textContent = summary.generated_at
      ? `最近记录 · 更新于 ${fmtTime(summary.generated_at, true)}`
      : "最近记录";
  } catch (error) {
    subtitle.textContent = `读取失败：${error.message || error}`;
    document.getElementById("games").innerHTML =
      '<p class="empty">暂时读不到棋局记录</p>';
  } finally {
    state.loading = false;
  }
}

document.getElementById("refresh").addEventListener("click", load);
load();
