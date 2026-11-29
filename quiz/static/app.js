const byId = (id) => document.getElementById(id);
const phases = { waiting: "待開始", live: "搶答中", ended: "已結束" };
let snapshot = {};
let rendered = "";
let revision = 0;
const receipts = new Map();
const tabIdKey = "quiz-tab-id";
let tabId = sessionStorage.getItem(tabIdKey);
if (!tabId) {
  tabId = crypto.randomUUID().replaceAll("-", "");
  sessionStorage.setItem(tabIdKey, tabId);
}

async function api(path, data) {
  const options = { headers: { "X-Tab-Id": tabId } };
  if (data !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const response = await fetch("/api/" + path, options);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error);
  return body;
}

function message(text, error = false) {
  const notice = byId("notice");
  notice.textContent = text;
  notice.classList.toggle("error", error);
  notice.hidden = !text;
}

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

async function mutate(button, action) {
  button.disabled = true;
  message("");
  try {
    await action();
  } catch (error) {
    message(error.message, true);
  } finally {
    try {
      await refresh();
    } catch (error) {
      message(error.message, true);
    }
    button.disabled = false;
  }
}

function onSubmit(id, action) {
  const form = byId(id);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form));
    mutate(event.submitter, () => action(data, form));
  });
}

function drawQuestions(state) {
  const items = byId("questions");
  const teacher = state.role === "teacher";
  const drafts = Object.fromEntries(
    Array.from(items.querySelectorAll("input[data-fill]"), (input) => [input.dataset.fill, input.value])
  );
  items.replaceChildren();
  for (const {number, labels, type, fillCount} of state.questions) {
    const article = document.createElement("article");
    article.append(element("h3", "第 " + number + " 題"));
    const winner = (state.results || state.submissions || []).find((entry) => entry.number === number);
    if (teacher) article.append(element("p", type + " · " + fillCount + " 個填空"));
    if (winner) {
      const detail = winner.team ? winner.team + (teacher && winner.nickname ? " · " + winner.nickname : "") + "　" + winner.answer : "無優勝組";
      article.append(element("p", detail));
    } else if (teacher) {
      if (state.activity.phase === "live") article.append(element("p", "尚無組別提交"));
    } else if (state.activity.phase === "live") {
      const key = state.activity.id + ":" + number;
      if (receipts.has(key)) {
        article.append(element("p", receipts.get(key) ? "搶答成功" : "本次未搶答成功"));
      } else {
        const form = document.createElement("form");
        const inputs = labels.map((caption, index) => {
          const label = element("label", caption || "第 " + number + " 題答案");
          const input = document.createElement("input");
          input.required = true;
          input.maxLength = 1000;
          input.dataset.fill = number + ":" + index;
          input.value = drafts[input.dataset.fill] || "";
          label.append(input);
          form.append(label);
          return input;
        });
        const button = element("button", "送出答案");
        form.append(button);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          mutate(button, async () => {
            const result = await api("submit", {activity: state.activity.id, number, answers: inputs.map(input => input.value)});
            receipts.set(key, result.accepted);
            rendered = "";
          });
        });
        article.append(form);
      }
    }
    items.append(article);
  }
}

function fillTeams(select, teams, selected) {
  select.replaceChildren(...teams.map(team => {
    const option = element("option", team.name);
    option.value = team.id;
    return option;
  }));
  if (selected !== undefined) select.value = selected;
}

function render(state) {
  const teacher = state.role === "teacher";
  const phase = state.activity?.phase;
  byId("dashboard").hidden = !state.role;
  byId("login").hidden = Boolean(state.role);
  byId("logout").hidden = !state.role;
  const waiting = phase === "waiting";
  byId("teacher-tools").hidden = !teacher || !state.activity;
  byId("create").hidden = !teacher;
  byId("team").hidden = !waiting;
  byId("csv").hidden = !teacher || phase !== "ended" || !state.activity?.title;
  byId("switch-team").hidden = teacher || !state.role || !waiting;
  if (!byId("switch-team").hidden) fillTeams(byId("switch-team").elements.team, state.teams, state.team);
  byId("import-panel").hidden = !waiting;
  byId("phase").textContent = phases[phase] || "尚未匯入";
  byId("title").textContent = teacher ? "老師工作台" : state.name || "";
  const count = state.questions?.length || 0;
  byId("summary").textContent = state.activity
    ? "活動代碼 " + state.activity.code + (state.activity.title ? " · " + state.activity.title + " · " + count + " 題" : "")
    : "尚未建立活動";
  byId("start").hidden = !teacher || !waiting || !count;
  byId("end").hidden = !teacher || phase !== "live";
  byId("export").hidden = !teacher || phase !== "ended" || !state.activity?.title;
  byId("activity").hidden = !state.questions?.length;
  if (teacher && state.teams) {
    byId("teams").replaceChildren(...state.teams.map(team =>
      element("li", team.name + " · " + team.members.length + " 人在線" +
        (team.members.length ? " · " + team.members.join("、") : ""))
    ));
  }
  if (state.questions?.length) {
    byId("activity-heading").textContent = phase === "ended" ? "搶答結果" : teacher ? "作答狀況" : "搶答題目";
    if (snapshot.activity?.id !== state.activity.id || snapshot.role !== state.role || snapshot.name !== state.name) {
      byId("questions").replaceChildren();
    }
    drawQuestions(state);
  }
}

async function refresh() {
  const version = ++revision;
  const state = await api("state");
  if (version !== revision) return;
  const serialized = JSON.stringify(state);
  if (rendered !== serialized) {
    render(state);
    rendered = serialized;
  }
  snapshot = state;
}

onSubmit("teacher-login", async (data, form) => {
  await api("login", { role: "teacher", ...data });
  form.reset();
});
let joinCode = "";
const codeInput = byId("student-login").elements.code;

function digitsOnly(value) {
  return value.replace(/[０-９]/g, (digit) => String(digit.charCodeAt(0) - 0xff10))
    .replace(/[^0-9]/g, "");
}

codeInput.addEventListener("input", () => {
  const value = codeInput.value;
  const digits = digitsOnly(value);
  if (digits !== value) {
    const caret = digitsOnly(value.slice(0, codeInput.selectionStart)).length;
    codeInput.value = digits;
    codeInput.setSelectionRange(caret, caret);
  }
  byId("join").hidden = true;
});
onSubmit("student-login", async ({ code }) => {
  const { teams } = await api("join-options", { code });
  if (codeInput.value !== code) return;
  joinCode = code;
  fillTeams(byId("join").elements.team, teams);
  byId("join").hidden = !teams.length;
  if (!teams.length) message("老師尚未設定組別。");
});
onSubmit("join", async ({ team, nickname }) => {
  await api("join", { code: joinCode, team: Number(team), nickname });
});
onSubmit("switch-team", async ({ team }) => {
  await api("join", { code: snapshot.activity.code, team: Number(team), nickname: snapshot.name });
});
onSubmit("team", async (data, form) => {
  await api("teams", { ...data, activity: snapshot.activity.id });
  form.reset();
});
byId("create").onclick = (event) => {
  const activity = snapshot.activity;
  if (activity && activity.phase !== "ended" && !confirm("要結束目前活動並建立新活動嗎？")) return;
  mutate(event.currentTarget, async () => {
    await api("activities", { activity: activity?.id ?? null, confirmed: true });
    byId("import").hidden = true;
  });
};
let selectedSource = "";
byId("source").addEventListener("input", () => { byId("import").hidden = true; });
onSubmit("source", async ({ source }) => {
  byId("import").hidden = true;
  const { worksheets } = await api("worksheets", { source });
  selectedSource = source;
  const options = worksheets.map((sheet) => {
    const option = element("option", sheet.title);
    option.value = sheet.sheetId;
    return option;
  });
  byId("import").elements.worksheet.replaceChildren(...options);
  byId("import").hidden = !options.length;
});
onSubmit("import", async ({ worksheet }) => {
  const result = await api("import", { activity: snapshot.activity.id, source: selectedSource, worksheet: Number(worksheet) });
  message("已匯入 " + result.count + " 題。之後寫回答案需要服務帳戶有編輯權限。" + (result.gaps.length ? " 缺少題號 " + result.gaps.join("、") : ""));
});
for (const [id, phase] of [["start", "live"], ["end", "ended"]]) {
  byId(id).onclick = (event) => {
    if (phase === "ended" && !confirm("確定要結束搶答並公布結果嗎？")) return;
    mutate(event.currentTarget, () => api("phase", { activity: snapshot.activity.id, phase, confirmed: true }));
  };
}
byId("logout").onclick = (event) => mutate(event.currentTarget, async () => {
  await api("logout", {});
  byId("questions").replaceChildren();
  byId("teams").replaceChildren();
  receipts.clear();
  byId("join").hidden = true;
  byId("import").hidden = true;
});
byId("export").onclick = (event) => {
  if (!confirm("確定要將優勝答案寫回原試算表嗎？")) return;
  mutate(event.currentTarget, async () => {
    const result = await api("export", { activity: snapshot.activity.id, confirmed: true });
    message(result.total ? "已確認 " + result.total + " 題，這次寫入 " + result.written + " 格。" : "沒有需要寫回的答案。");
  });
};
byId("csv").onclick = () => {
  window.location.assign("/api/results.csv?activity=" + snapshot.activity.id + "&tab=" + tabId);
};

refresh().catch(() => message("無法連線，正在重試。", true));
const updates = new EventSource("/api/events?tab=" + encodeURIComponent(tabId));
updates.addEventListener("update", () => refresh().catch(() => {}));
updates.onerror = () => message("即時連線中斷，瀏覽器正在重試。", true);
