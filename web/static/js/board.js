// 내전 보드 (보기 모드). 처음 상태를 그리고, 웹소켓으로 바뀐 상태를 받아 다시 그린다.
(function () {
  "use strict";
  const EMBLEM = (key) =>
    `https://raw.communitydragon.org/latest/plugins/rcp-fe-lol-static-assets/global/default/images/ranked-mini-crests/${key}.svg`;

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };

  function tierBadge(tier) {
    const badge = el("span", "tier");
    badge.style.setProperty("--tier-color", `var(--tier-${tier.key})`);
    const img = el("img");
    img.src = EMBLEM(tier.key);
    img.alt = "";
    img.onerror = () => img.remove();
    badge.append(img, document.createTextNode(tier.label));
    return badge;
  }

  function playerCard(p) {
    const card = el("div", "player");
    const avatar = el("img", "avatar avatar-40");
    avatar.src = p.avatar;
    avatar.alt = "";
    avatar.onerror = () => { avatar.src = "/static/img/avatar-default.png"; };
    const body = el("div", "player-body");
    const nameRow = el("div", "player-name-row");
    nameRow.append(el("span", "player-name", p.name));
    if (p.captain) nameRow.append(el("span", "chip chip-captain", "팀장"));
    if (p.opgg) {
      const link = el("a", "opgg", "OP.GG ↗");
      link.href = p.opgg;
      link.target = "_blank";
      link.rel = "noopener";
      link.title = p.riotId || "";
      nameRow.append(link);
    }
    const meta = el("div", "player-meta");
    meta.append(tierBadge(p.tier), document.createTextNode(p.lines));
    body.append(nameRow, meta);
    card.append(avatar, body);
    return card;
  }

  function renderSteps(state) {
    const box = $("b-steps");
    box.replaceChildren();
    state.steps.forEach((name, i) => {
      if (i > 0) box.append(el("li", "step-line"));
      const li = el("li", "step");
      const cur = state.currentStep;
      const done = cur != null && i < cur;
      if (cur === i) li.classList.add("is-current");
      if (done) li.classList.add("is-done");
      li.append(el("span", "num", done ? "✓" : String(i + 1)), document.createTextNode(name));
      box.append(li);
    });
  }

  function render(state) {
    $("b-title").textContent = state.title;
    $("b-status").textContent = state.statusLabel;
    $("b-when").textContent = `${state.when} · ${state.capacity}명`;
    document.title = `${state.title} · 롤이방 내전 보드`;
    renderSteps(state);
    $("b-section-title").textContent = state.status === "recruiting" ? "참가자 모집 중" : "참가자";
    $("b-section-desc").textContent = state.stageText;
    $("b-count").textContent = `참가자 ${state.participants.length} / ${state.capacity}`;

    const grid = $("b-participants");
    grid.replaceChildren(...state.participants.map(playerCard));
    if (!state.participants.length) grid.append(el("div", "empty", "아직 참가자가 없어요."));

    $("b-reserve-title").textContent = `예비 목록 (${state.reserves.length})`;
    const list = $("b-reserves");
    list.replaceChildren(...state.reserves.map((p, i) => {
      const li = el("li");
      li.append(el("span", "rank", String(i + 1)), playerCard(p));
      return li;
    }));
    if (!state.reserves.length) list.append(el("li", "empty", "예비 인원이 없어요."));
  }

  function connect(id) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws/scrims/${id}`);
    ws.onopen = () => { $("live").textContent = "● 실시간 연결됨"; };
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "state") render(msg.state);
    };
    ws.onclose = () => {
      $("live").textContent = "연결이 끊겼어요. 다시 연결하는 중…";
      setTimeout(() => connect(id), 3000);
    };
  }

  function toast(text) {
    const t = $("toast");
    t.textContent = text;
    t.hidden = false;
    clearTimeout(t._timer);
    t._timer = setTimeout(() => { t.hidden = true; }, 2500);
  }

  const copy = $("copy-link");
  if (copy) copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(copy.dataset.url || location.href);
      toast("링크를 복사했어요.");
    } catch (e) {
      toast("복사하지 못했어요. 주소창의 주소를 복사해 주세요.");
    }
  });

  const initial = JSON.parse($("initial-state").textContent);
  render(initial);
  connect(initial.id);
})();
