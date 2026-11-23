// 膳食规划 Agent 演示前端：调用 OpenAI 兼容的 /v1/chat/completions，把回复解析成菜品卡片。
// 回复文本的格式由 api/pipeline.render() 决定：首行「为您安排N人的X：」，随后「1. 菜名」，再是说明行。
(() => {
  "use strict";

  const API = "/v1/chat/completions";
  const HINT_LINE = "想调整口味、人数、忌口，或者换掉哪道菜，直接告诉我。";
  const HEAD_RE = /^(为您安排|已为您调整|当前方案还是)(\d+)人的(.+?)：$/;
  const DISH_RE = /^(\d+)\.\s*(.+)$/;

  const $ = (id) => document.getElementById(id);
  const el = {
    status: $("status"), sessionId: $("sessionId"), resetBtn: $("resetBtn"),
    log: $("chatLog"), empty: $("chatEmpty"), chips: $("chips"), chipsToggle: $("chipsToggle"),
    form: $("composer"), input: $("input"), send: $("sendBtn"),
    profile: $("profile"), stream: $("streamToggle"),
    planTitle: $("planTitle"), planMeta: $("planMeta"), planVersion: $("planVersion"),
    restorePlan: $("restorePlan"),
    profileCard: $("profileCard"), dishes: $("dishes"), notes: $("notes"),
    mTtft: $("mTtft"), mTotal: $("mTotal"), mTurns: $("mTurns"),
    drawer: $("drawer"), drawerRole: $("drawerRole"), drawerTitle: $("drawerTitle"),
    drawerBody: $("drawerBody"), drawerClose: $("drawerClose"),
  };

  const state = {
    sessionId: "",
    messages: [],
    busy: false,
    planVersion: 0,
    lastDishes: [],
    recipes: new Map(),
    profiles: [],
  };

  // ── 工具 ─────────────────────────────────────────────────────────────────

  function h(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c == null || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  const newSessionId = () =>
    "web-" + (crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).slice(2, 10));
  const fmtMs = (ms) => (ms == null ? "-" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`);
  const scrollLog = () => { el.log.scrollTop = el.log.scrollHeight; };

  // ── 后端状态 ─────────────────────────────────────────────────────────────

  async function checkHealth() {
    const text = el.status.querySelector(".status__text");
    try {
      const r = await fetch("/healthz", { cache: "no-store" });
      const d = await r.json();
      const ok = r.ok && d.status === "ok";
      el.status.classList.toggle("is-ok", ok);
      el.status.classList.toggle("is-down", !ok);
      const mode = {rule: "规则模式", "rule+llm": "规则模式 · 已配置模型"}[d.source];
      text.textContent = ok ? (d.ready ? (mode || "服务在线") : "服务启动中") : "服务异常";
    } catch {
      el.status.classList.remove("is-ok");
      el.status.classList.add("is-down");
      text.textContent = "后端未连接";
    }
  }

  // ── 档案与快捷提问 ───────────────────────────────────────────────────────

  function profileSummary(p) {
    const bits = [`${p["性别"] || ""} ${p["年龄"] ?? ""}岁`.trim()];
    if (p["过敏食材"]?.length) bits.push(`过敏：${p["过敏食材"].join("、")}`);
    if (p["健康需求"]?.length) bits.push(p["健康需求"].join("、"));
    return bits.join(" · ");
  }

  async function loadProfiles() {
    try {
      const d = await (await fetch("/web-api/profiles")).json();
      state.profiles = d.profiles || [];
      for (const p of state.profiles) {
        el.profile.append(h("option", { value: p.id }, `档案 ${p.id} · ${profileSummary(p)}`));
      }
    } catch { /* 档案只是辅助展示，拿不到就只用对话 */ }
  }

  function renderProfileCard() {
    const p = state.profiles.find((x) => String(x.id) === el.profile.value);
    el.profileCard.hidden = !p;
    el.profileCard.replaceChildren();
    if (!p) return;
    const rows = [
      ["性别年龄", `${p["性别"]} · ${p["年龄"]}岁`],
      ["特殊人群", (p["特殊人群"] || []).join("、")],
      ["口味", p["口味偏好"]],
      ["过敏", (p["过敏食材"] || []).join("、")],
      ["健康需求", (p["健康需求"] || []).join("、")],
    ].filter(([, v]) => v);
    el.profileCard.append(
      h("strong", {}, `健康档案 ${p.id}`),
      ...rows.map(([k, v]) => h("span", {}, `${k}：${v}`)),
    );
  }

  async function loadCases() {
    let cases = [];
    try { cases = (await (await fetch("/web-api/cases")).json()).cases || []; } catch { /* 用默认 */ }
    if (!cases.length) {
      cases = [
        { user_messages: ["晚上两个人吃，最近胃口不太好"] },
        { user_messages: ["想做个四菜一汤，营养均衡一点的，小孩不吃辣，老人牙口不好"] },
      ];
    }
    // 先放多轮用例，演示价值更高
    cases.sort((a, b) => b.user_messages.length - a.user_messages.length);
    for (const c of cases) {
      const turns = c.user_messages;
      el.chips.append(h("button", {
        class: "chip" + (turns.length > 1 ? " chip--multi" : ""),
        type: "button",
        title: turns.join(" → "),
        onclick: () => runCase(turns),
      }, turns[0]));
    }
    updateChipsToggle(cases.length);
  }

  // 用例默认只露两行，放不下时显示「展开全部」
  function updateChipsToggle(total) {
    const open = el.chips.classList.contains("is-open");
    el.chipsToggle.hidden = !open && el.chips.scrollHeight <= el.chips.clientHeight + 1;
    el.chipsToggle.setAttribute("aria-expanded", String(open));
    el.chipsToggle.textContent = open ? "收起" : `展开全部用例（${total}）`;
  }

  async function runCase(turns) {
    if (state.busy) return;
    resetSession();
    for (const t of turns) {
      const ok = await send(t);
      if (!ok) break;
    }
  }

  // ── 会话 ─────────────────────────────────────────────────────────────────

  function resetSession() {
    state.sessionId = newSessionId();
    state.messages = [];
    state.planVersion = 0;
    state.lastDishes = [];
    el.sessionId.textContent = state.sessionId;
    el.log.replaceChildren(el.empty);
    el.empty.hidden = false;
    el.mTtft.textContent = "-";
    el.mTotal.textContent = "-";
    el.mTurns.textContent = "0";
    renderPlan(null);
  }

  function addBubble(role, text = "") {
    el.empty.hidden = true;
    const body = h("div", { class: "msg__body" }, text);
    const who = role === "user" ? "你" : role === "error" ? "系统" : "膳食规划";
    el.log.append(h("div", { class: `msg msg--${role === "user" ? "user" : role === "error" ? "error" : "bot"}` },
      h("span", { class: "msg__who" }, who), body));
    scrollLog();
    return body;
  }

  function setBusy(busy) {
    state.busy = busy;
    el.send.disabled = busy;
    el.restorePlan.disabled = busy;
    el.profile.disabled = busy;
    el.send.textContent = busy ? "生成中" : "发送";
    el.chips.querySelectorAll("button").forEach((b) => { b.disabled = busy; });
  }

  const memberRows = $("nutritionMembers");
  function nutritionMember() {
    if (memberRows.children.length >= 20) return;
    const name = h("input", {name: "name", required: true, maxlength: 24, type: "text"});
    const profile = h("select", {name: "profile_id"}, h("option", {value: ""}, "不使用档案"),
      ...state.profiles.map((item) => h("option", {value: item.id}, `档案 ${item.id}`)));
    const number = (name, min, value) => h("input", {name, type: "number", min, value, step: "any"});
    const row = h("div", {class: "member-row"},
      h("label", {class: "field"}, "名称", name),
      h("label", {class: "field"}, "档案", profile),
      h("label", {class: "field"}, "相对份量", number("share", 0.01, 1)),
      h("label", {class: "field"}, "本餐钠上限（毫克）", number("max_sodium_mg", 0)),
      h("label", {class: "field"}, "本餐蛋白质下限（克）", number("min_protein_g", 0)),
      h("button", {type: "button", class: "btn btn--text", onclick: () => row.remove()}, "移除"));
    memberRows.append(row);
    name.focus();
  }
  $("addNutritionMember").addEventListener("click", nutritionMember);

  async function send(text) {
    text = text.trim();
    if (!text || state.busy) return false;
    const members = [];
    for (const row of memberRows.children) {
      const member = {};
      for (const input of row.querySelectorAll("input, select")) {
        if (!input.reportValidity()) return false;
        if (input.value.trim()) member[input.name] = input.name === "name" ? input.value.trim() : Number(input.value);
      }
      members.push(member);
    }
    setBusy(true);
    addBubble("user", text);
    state.messages.push({ role: "user", content: text });

    const body = {
      model: "meal-agent",
      stream: el.stream.checked,
      session_id: state.sessionId,
      messages: state.messages,
    };
    if (el.profile.value) body.profile_id = Number(el.profile.value);
    body.nutrition_members = members;

    const bubble = addBubble("bot");
    bubble.classList.add("is-typing");
    const t0 = performance.now();
    let ttft = null;
    let reply = "";
    let recipeIds = [];

    try {
      const r = await fetch(API, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        let msg = `HTTP ${r.status}`;
        try { msg = (await r.json()).error?.message || msg; } catch { /* 非 JSON */ }
        throw new Error(msg);
      }
      if (body.stream) {
        for await (const frame of readSSE(r)) {
          if (Array.isArray(frame.x_agent?.recipe_ids)) recipeIds = frame.x_agent.recipe_ids;
          const delta = frame.choices?.[0]?.delta?.content;
          if (!delta) continue;
          if (ttft == null) ttft = performance.now() - t0; // 以首个含 content 的块计时（契约 §5.1）
          reply += delta;
          bubble.textContent = reply;
          scrollLog();
        }
      } else {
        const d = await r.json();
        reply = d.choices?.[0]?.message?.content || "";
        if (Array.isArray(d.x_agent?.recipe_ids)) recipeIds = d.x_agent.recipe_ids;
        ttft = performance.now() - t0;
        bubble.textContent = reply;
      }
    } catch (err) {
      bubble.parentElement.remove();
      state.messages.pop();
      addBubble("error", `请求失败：${err.message}`);
      setBusy(false);
      return false;
    } finally {
      bubble.classList.remove("is-typing");
    }

    state.messages.push({ role: "assistant", content: reply });
    el.mTtft.textContent = fmtMs(ttft);
    el.mTotal.textContent = fmtMs(performance.now() - t0);
    el.mTurns.textContent = String(state.messages.filter((m) => m.role === "user").length);
    await renderPlan(parseReply(reply, recipeIds));
    setBusy(false);
    return true;
  }

  async function* readSSE(response) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        for (const line of frame.split("\n")) {
          if (!line.startsWith("data:")) continue; // 跳过 ": keep-alive" 心跳
          const data = line.slice(5).trim();
          if (data === "[DONE]") return;
          try {
            yield JSON.parse(data);
          } catch { /* 忽略坏帧 */ }
        }
      }
    }
  }

  // ── 方案解析与渲染 ───────────────────────────────────────────────────────

  function parseReply(text, recipeIds) {
    const plan = { head: null, dishes: [], notes: [] };
    let readingDishes = false;
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (!line || line === HINT_LINE) continue;
      let m;
      if (!plan.head && (m = line.match(HEAD_RE))) {
        plan.head = { lead: m[1], people: Number(m[2]), meal: m[3] };
        readingDishes = true;
      } else if (readingDishes && (m = line.match(DISH_RE)) && Number(m[1]) === plan.dishes.length + 1) {
        plan.dishes.push({ name: m[2].trim(), id: recipeIds[plan.dishes.length] });
      } else {
        readingDishes = false;
        plan.notes.push(line);
      }
    }
    return plan;
  }

  async function fetchRecipes(ids) {
    const missing = ids.filter((id) => id && !state.recipes.has(id));
    if (!missing.length) return;
    const qs = missing.map((id) => "id=" + encodeURIComponent(id)).join("&");
    try {
      const d = await (await fetch("/web-api/recipes?" + qs)).json();
      for (const id of missing) {
        const card = d.recipes?.[id];
        if (card?.dish_id === id) state.recipes.set(id, card);
      }
    } catch { /* 详情拿不到也照常显示菜名 */ }
  }

  async function renderPlan(plan) {
    el.notes.replaceChildren();
    el.restorePlan.hidden = state.planVersion < 2;
    if (!plan || !plan.dishes.length) {
      if (plan) renderNotes(plan.notes);
      state.lastDishes = [];
      el.planTitle.textContent = "当前方案";
      el.planMeta.textContent = "尚未生成";
      el.planVersion.hidden = true;
      el.dishes.replaceChildren(h("div", { class: "dishes__empty" },
        h("span", { class: "dishes__empty-mark", "aria-hidden": "true" }), h("p", {}, "方案会显示在这里")));
      return;
    }

    const keys = plan.dishes.map(({ id, name }) => id || name);
    await fetchRecipes(plan.dishes.map(({ id }) => id));
    const prev = new Set(state.lastDishes);
    const isUpdate = state.lastDishes.length > 0;
    if (plan.head?.lead !== "当前方案还是") state.planVersion += 1;
    state.planVersion ||= 1;

    const meal = plan.head && plan.head.meal !== "这顿饭" ? plan.head.meal : "一餐";
    el.planTitle.textContent = plan.head ? `${plan.head.people} 人${meal}` : "当前方案";
    el.planMeta.textContent = `${plan.dishes.length} 道菜 · ${plan.head?.lead || "推荐"}`;
    el.planVersion.hidden = false;
    el.planVersion.textContent = `方案 v${state.planVersion}`;
    el.restorePlan.hidden = state.planVersion < 2;

    el.dishes.replaceChildren(...plan.dishes.map((dish, i) =>
      dishCard(dish, i, isUpdate && !prev.has(keys[i]))));
    renderNotes(plan.notes);
    state.lastDishes = keys;
  }

  function renderNotes(notes) {
    for (const note of notes) {
      const summary = /^(已识别条件|已满足|未满足|待确认)：(.+)$/.exec(note);
      el.notes.append(summary
        ? h("li", { class: ["已识别条件", "已满足"].includes(summary[1]) ? "notes__matched" : "notes__attention" },
          h("strong", {}, summary[1]), ` · ${summary[2]}`)
        : h("li", {}, note));
    }
  }

  function dishCard({ name, id }, i, changed) {
    const r = state.recipes.get(id);
    const no = String(i + 1).padStart(2, "0");
    const cls = "dish" + (changed ? " is-changed" : "") + (r ? "" : " dish--missing");
    const meta = r ? [
      r.duration_min ? `约 ${r.duration_min} 分钟` : "总时长待确认",
      r.meat_veg, r.temp,
      (r.cook_method || []).join("/") || null,
    ].filter(Boolean) : ["菜谱库中未找到详情"];
    const tags = r ? (r.raw_label || []).slice(0, 4).map((t) => h("span", { class: "tag" }, t)) : [];
    const allergens = r ? (r.allergens || []).map((a) => h("span", { class: "tag tag--warn" }, `含${a}`)) : [];
    return h(r ? "button" : "div", {
      class: cls,
      type: r ? "button" : null,
      "data-dish-id": id,
      style: `animation-delay:${i * 60}ms`,
      onclick: r ? () => openDrawer(r) : null,
      "aria-label": r ? `查看 ${name} 的做法` : null,
    },
    h("span", { class: "dish__no" }, no),
    r?.role ? h("span", { class: "dish__role" }, r.role) : null,
    h("span", { class: "dish__name" }, name),
    h("span", { class: "dish__meta" }, meta.map((m) => h("span", {}, m))),
    h("span", { class: "dish__tags" }, allergens, tags));
  }

  function openDrawer(r) {
    el.drawerRole.textContent = [r.role, r.meat_veg, r.temp].filter(Boolean).join(" · ");
    el.drawerTitle.textContent = r.name;
    const facts = [
      ["耗时", r.duration_min ? `${r.duration_min} 分钟` : "待确认"],
      ["烹调", (r.cook_method || []).join("、") || "-"],
      ["过敏原", (r.allergens || []).join("、") || "未标注"],
    ];
    el.drawerBody.replaceChildren(
      h("dl", { class: "facts" }, facts.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, v)))),
      r.raw_label?.length ? h("section", {}, h("h4", {}, "标签"),
        h("div", { class: "dish__tags" }, r.raw_label.map((t) => h("span", { class: "tag" }, t)))) : null,
      r.ingredients?.length ? h("section", {}, h("h4", {}, "食材"),
        h("ul", { class: "ingredients" }, r.ingredients.map((x) =>
          h("li", {}, h("span", {}, x.name), h("span", {}, x.amount))))) : null,
      r.steps?.length ? h("section", {}, h("h4", {}, "做法"),
        h("ol", { class: "steps" }, r.steps.map((s) => h("li", {}, s.replace(/^第\d+步[：:]\s*/, ""))))) : null,
    );
    el.drawer.showModal();
  }

  // ── 事件 ─────────────────────────────────────────────────────────────────

  el.form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = el.input.value;
    if (!text.trim() || state.busy) return;
    el.input.value = "";
    send(text);
  });
  el.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      el.form.requestSubmit();
    }
  });
  el.chipsToggle.addEventListener("click", () => {
    el.chips.classList.toggle("is-open");
    el.chips.scrollTop = 0;
    updateChipsToggle(el.chips.children.length);
  });
  window.addEventListener("resize", () => updateChipsToggle(el.chips.children.length));
  el.resetBtn.addEventListener("click", () => { if (!state.busy) resetSession(); });
  el.restorePlan.addEventListener("click", () => send("恢复上一版"));
  el.profile.addEventListener("change", () => {
    resetSession();
    renderProfileCard();
  });
  el.drawerClose.addEventListener("click", () => el.drawer.close());
  el.drawer.addEventListener("click", (e) => { if (e.target === el.drawer) el.drawer.close(); });

  // 技术链路：滚动到可见时从 01 到 06 依次点亮
  const pipeline = document.getElementById("pipeline");
  if ("IntersectionObserver" in window) {
    new IntersectionObserver((entries, obs) => {
      if (entries.some((e) => e.isIntersecting)) {
        pipeline.classList.add("is-active");
        obs.disconnect();
      }
    }, { threshold: 0.35 }).observe(pipeline);
  } else {
    pipeline.classList.add("is-active");
  }

  resetSession();
  checkHealth();
  setInterval(checkHealth, 15000);
  loadProfiles();
  loadCases();
})();
