"use strict";

const byId = (id) => document.getElementById(id);
const adminPage = location.pathname === "/admin";
const settingsPage = location.pathname === "/settings";
const historyPage = location.pathname === "/history";
const secondaryPage = adminPage || settingsPage || historyPage;
const regionNames = { national: "전국 공통", gwangmyeong: "광명시", gongju: "공주시" };
const historyDate = new Intl.DateTimeFormat("ko-KR", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Seoul",
});
const durationNumber = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 2 });
const cloudLabels = {
  not_requested: "사용 안 함",
  insufficient_local_evidence: "보완할 로컬 근거 없음",
  no_additional_guidance: "추가 안내 없음",
  no_approved_evidence: "전송 승인된 직접 근거 없음",
  summarized: "요약 완료",
  supplemented: "보완 완료",
  unavailable: "보완 실패 · 로컬 결과 표시",
};
let loginEmail = "";
let nextResend = 0;
let resendTimer;
let signedInVersion = 0;
let answerPromptSettings = null;
let features = {};
let pendingPreferences = Promise.resolve();
let historyBefore = null;
let historyLoad = 0;
let historyRead = 0;
let historyFilters = new URLSearchParams();
let displayedHistoryId = null;
let currentSearchSnapshot = null;
let activeSourceDraft = null;

const sidebar = byId("sidebar");
const toggle = byId("menu-toggle");
const narrowScreen = matchMedia("(max-width: 52rem)");
let desktopMenuOpen = true;
let drawerOpen = false;
try {
  desktopMenuOpen = localStorage.getItem("dolbom.menu.collapsed") !== "1";
} catch { /* The menu also works without browser storage. */ }

function renderMenu() {
  const modal = narrowScreen.matches && drawerOpen;
  const open = narrowScreen.matches ? drawerOpen : desktopMenuOpen;
  document.documentElement.dataset.menu = open ? "open" : "closed";
  sidebar.hidden = !open;
  byId("drawer-shade").hidden = !modal;
  byId("app-area").inert = modal;
  document.querySelector(".skip").inert = modal;
  if (modal) {
    sidebar.setAttribute("role", "dialog");
    sidebar.setAttribute("aria-modal", "true");
  } else {
    sidebar.removeAttribute("role");
    sidebar.removeAttribute("aria-modal");
  }
  toggle.setAttribute("aria-expanded", String(open));
  toggle.title = open ? "메뉴 접기" : "메뉴 열기";
  toggle.setAttribute("aria-label", toggle.title);
}

function closeDrawer() {
  drawerOpen = false;
  renderMenu();
  toggle.focus();
}

toggle.addEventListener("click", () => {
  if (narrowScreen.matches) {
    drawerOpen = true;
    renderMenu();
    byId("drawer-close").focus();
  } else {
    desktopMenuOpen = !desktopMenuOpen;
    try { localStorage.setItem("dolbom.menu.collapsed", desktopMenuOpen ? "0" : "1"); } catch {}
    renderMenu();
  }
});
byId("drawer-close").addEventListener("click", closeDrawer);
byId("drawer-shade").addEventListener("click", closeDrawer);
byId("login-link").addEventListener("click", (event) => {
  event.preventDefault();
  if (drawerOpen) closeDrawer();
  byId(byId("code-form").hidden ? "email" : "code").focus();
});
sidebar.addEventListener("keydown", (event) => {
  if (!drawerOpen) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeDrawer();
  } else if (event.key === "Tab") {
    const controls = [...sidebar.querySelectorAll("a[href],button:enabled")].filter(el => el.getClientRects().length);
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first || !event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  }
});
narrowScreen.addEventListener("change", () => {
  const hadFocus = sidebar.contains(document.activeElement);
  drawerOpen = false;
  renderMenu();
  if (hadFocus) toggle.focus();
});
renderMenu();

async function request(path, data, method = data === undefined ? "GET" : "POST") {
  const options = { method, credentials: "same-origin" };
  if (path === "/search-preferences" && method === "POST") options.keepalive = true;
  if (data !== undefined) {
    const file = data instanceof File;
    options.headers = { "Content-Type": file ? "application/octet-stream" : "application/json" };
    options.body = file ? data : JSON.stringify(data);
  }
  const response = await fetch(`/api/v1${path}`, options);
  const body = await response.json();
  if (!response.ok) {
    const error = new Error(body.error || "요청을 처리하지 못했습니다.");
    error.status = response.status;
    throw error;
  }
  return body;
}

async function showUser(user, sessionFeatures) {
  const version = ++signedInVersion;
  if (drawerOpen) closeDrawer();
  byId("account").hidden = !user;
  byId("session-actions").hidden = !user;
  byId("sign-in").hidden = Boolean(user);
  byId("workspace").hidden = true;
  byId("history").hidden = true;
  byId("search-intro").hidden = secondaryPage;
  byId("admin").hidden = true;
  byId("user-settings-page").hidden = true;
  byId("admin-link").hidden = user?.role !== "admin";
  byId("login-link").hidden = Boolean(user);
  for (const id of ["user-link", "history-link", "settings-link"]) byId(id).hidden = !user;
  const activeId = !user ? "login-link" : adminPage ? "admin-link" : settingsPage ? "settings-link" : historyPage ? "history-link" : "user-link";
  for (const link of sidebar.querySelectorAll("nav a")) {
    if (link.id === activeId) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const pageName = byId(activeId).textContent.trim();
  byId("current-page").textContent = pageName;
  document.title = pageName + " | 돌봄연대";
  const role = user?.role === "admin" ? "관리자" : "이용자";
  byId("account-name").textContent = user ? `${user.email} · ${role}` : "";
  if (user) byId("account").setAttribute("aria-label", `${user.email} · ${role} 사용자 설정 열기`);
  else byId("account").removeAttribute("aria-label");
  if (!user) {
    features = {};
    answerPromptSettings = null;
    byId("answer-prompt-form").reset();
    for (const control of byId("answer-prompt-form").elements) control.disabled = true;
    byId("prompt-evidence-rules").textContent = "";
    byId("answer-prompt-status").textContent = "";
    for (const id of ["ask-form", "publish-form", "memory-form", "passage-form"]) byId(id).reset();
    for (const id of ["answer-list", "related-list", "passage-list", "cloud-guidance-list", "ai-summary-text"]) byId(id).replaceChildren();
    for (const id of ["ask-status", "publish-status", "result-message", "memory-status", "passage-status", "preference-status"]) byId(id).textContent = "";
    byId("external-model-option").hidden = true;
    for (const id of ["use-search-memory", "use-care-profile"]) byId(id).disabled = true;
    byId("retrieval-option").hidden = true;
    byId("forget-memory").hidden = true;
    byId("results").hidden = true;
    byId("history-list").replaceChildren();
    byId("history-enabled").checked = false;
    byId("history-enabled").disabled = true;
    byId("history-status").textContent = "";
    byId("history-more").hidden = true;
    displayedHistoryId = null;
    currentSearchSnapshot = null;
    activeSourceDraft = null;
    byId("source-review-form").hidden = true;
    byId("source-chunks").replaceChildren();
    if (secondaryPage) location.replace("/");
    return;
  }
  try {
    const [capabilities, memory, preferences, careChoices] = await Promise.all([
      sessionFeatures ?? request("/me").then((body) => body.features),
      adminPage ? { region: null } : request("/memory").catch(() => ({ region: null })),
      request("/search-preferences").catch(() => null),
      secondaryPage ? {} : request("/care-profiles?brief=1").catch(() => ({})),
    ]);
    if (version !== signedInVersion) return;
    features = capabilities;
    byId("external-model-option").hidden = !features.external_model_test;
    byId("retrieval-option").hidden = !features.retrieval_comparison;
    byId("forget-memory").hidden = !memory.region;
    byId("memory-region").value = memory.region ?? "national";
    const profileRegion = preferences?.use_care_profile === false ? null : careChoices.region_hint;
    byId("region").value = preferences?.region ?? memory.region ?? profileRegion ?? "national";
    byId("retrieval-mode").value = features.retrieval_comparison && preferences?.retrieval === "keyword" ? "keyword" : "hybrid";
    byId("external-model-test").checked = features.external_model_test && preferences?.allow_external_model === true;
    byId("use-search-memory").checked = preferences?.use_search_memory === true;
    byId("use-care-profile").checked = preferences?.use_care_profile !== false;
    for (const id of ["use-search-memory", "use-care-profile"]) byId(id).disabled = !preferences;
    if (!preferences) byId(adminPage ? "admin-preference-status" : "preference-status").textContent =
      "마지막 검색 선택을 불러오지 못했습니다.";
  } catch {
    if (version === signedInVersion) byId(adminPage ? "admin-preference-status" : "preference-status").textContent =
      "계정의 검색 설정을 불러오지 못했습니다.";
  } finally {
    if (version === signedInVersion) {
      byId("workspace").hidden = secondaryPage;
      byId("admin").hidden = !adminPage || user.role !== "admin";
      byId("user-settings-page").hidden = !settingsPage;
      if (historyPage) {
        byId("history").hidden = false;
        loadHistory();
      }
      if (settingsPage) {
        loadHistorySettings();
        loadPrivateSettings(version);
      }
      if (adminPage && user.role === "admin") {
        refreshSourceDrafts();
        loadModelSettings(version);
        loadAnswerPrompt(version);
      }
    }
  }
}

function saveSearchPreferences(changes) {
  const version = signedInVersion;
  const status = byId(adminPage ? "admin-preference-status" : settingsPage ? "settings-preference-status" : "preference-status");
  pendingPreferences = pendingPreferences.then(async () => {
    if (version !== signedInVersion) return;
    try {
      await request("/search-preferences", changes);
      if (version === signedInVersion) status.textContent = "";
    } catch {
      if (version === signedInVersion) status.textContent = "마지막 검색 선택을 저장하지 못했습니다.";
    }
  });
  return pendingPreferences;
}

byId("region").addEventListener("change", (event) => saveSearchPreferences({ region: event.target.value }));
byId("retrieval-mode").addEventListener("change", (event) => saveSearchPreferences({ retrieval: event.target.value }));
byId("external-model-test").addEventListener("change", (event) => saveSearchPreferences({ allow_external_model: event.target.checked }));
for (const [id, key] of [["use-search-memory", "use_search_memory"], ["use-care-profile", "use_care_profile"]]) {
  byId(id).addEventListener("change", async ({target}) => {
    const version = signedInVersion;
    const enabled = target.checked;
    target.disabled = true;
    try {
      await request("/search-preferences", { [key]: enabled });
      if (version === signedInVersion) byId("memory-use-status").textContent = "개인 메모리 설정을 저장했습니다.";
    } catch {
      if (version === signedInVersion) {
        target.checked = !enabled;
        byId("memory-use-status").textContent = "설정을 저장하지 못했습니다. 다시 시도하세요.";
      }
    } finally {
      if (version === signedInVersion) target.disabled = false;
    }
  });
}

function bindForm(formId, statusId, pending, submit) {
  const form = byId(formId);
  const status = byId(statusId);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button[type='submit']");
    button.disabled = true;
    status.textContent = pending;
    try {
      status.textContent = await submit(form);
    } catch (error) {
      if (error.status === 401 && !["email-form", "code-form"].includes(formId)) {
        showUser(null);
        byId("login-status").textContent = "로그인 시간이 만료되었습니다. 다시 로그인하세요.";
      } else {
        status.textContent = error.message;
      }
    } finally {
      button.disabled = false;
    }
  });
}

function node(tag, value, className) {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  return element;
}

function sourceCard(item, number) {
  const { citation } = item;
  const card = node("article", "", "card");
  const title = node("h4", "");
  if (number) {
    card.id = `result-source-${number}`;
    card.tabIndex = -1;
    title.append(`[${number}] `);
  }
  const link = node("a", citation.title);
  const url = new URL(citation.url);
  if (url.protocol === "https:") {
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }
  title.append(link);
  if (item.topic) card.append(node("p", item.topic, "agency"));
  const sourceRegion = regionNames[citation.region];
  card.append(
    node("p", sourceRegion ? `${sourceRegion} · ${citation.agency}` : citation.agency, "agency"),
    title,
    node("p", item.text),
    node("p", `${citation.locator} · 확인일 ${citation.checked_on}`, "source-detail"),
  );
  if (item.relation) card.append(node("p", item.relation.evidence, "source-detail"));
  return card;
}

function updateResend() {
  const seconds = Math.max(0, Math.ceil((nextResend - Date.now()) / 1000));
  byId("resend").disabled = seconds > 0;
  byId("resend").textContent = seconds ? `코드 다시 받기 (${seconds}초)` : "코드 다시 받기";
  if (!seconds) clearInterval(resendTimer);
}

async function sendCode(email) {
  const result = await request("/session/request-code", { email });
  loginEmail = email;
  byId("code-destination").textContent = `${email}로 받은 코드를 입력하세요. 코드는 10분 동안 유효합니다.`;
  byId("email-form").hidden = true;
  byId("code-form").hidden = false;
  byId("code-form").reset();
  byId("code").focus();
  nextResend = Date.now() + result.resend_after * 1000;
  clearInterval(resendTimer);
  resendTimer = setInterval(updateResend, 1000);
  updateResend();
  return result.message;
}

function resetLogin() {
  loginEmail = "";
  clearInterval(resendTimer);
  byId("email-form").hidden = false;
  byId("code-form").hidden = true;
  byId("code-form").reset();
  byId("login-status").textContent = "";
}

bindForm("email-form", "login-status", "인증코드를 요청하는 중입니다.", () => sendCode(byId("email").value.trim()));
bindForm("code-form", "login-status", "인증코드를 확인하는 중입니다.", async () => {
  try {
    const { user } = await request("/session", { email: loginEmail, code: byId("code").value });
    resetLogin();
    await showUser(user);
    byId("question").focus();
    return "";
  } finally {
    byId("code").value = "";
  }
});

byId("resend").addEventListener("click", async () => {
  const resend = byId("resend");
  const change = byId("change-email");
  resend.disabled = true;
  change.disabled = true;
  byId("login-status").textContent = "인증코드를 다시 요청하는 중입니다.";
  try {
    byId("login-status").textContent = await sendCode(loginEmail);
  } catch (error) {
    byId("login-status").textContent = error.message;
  } finally {
    change.disabled = false;
    updateResend();
  }
});

byId("change-email").addEventListener("click", () => {
  resetLogin();
  byId("email").focus();
});

bindForm("ask-form", "ask-status", "공식 자료를 검색 중입니다.", async (form) => {
  byId("results").hidden = true;
  const payload = Object.fromEntries(new FormData(form));
  if (features.external_model_test) payload.allow_external_model = byId("external-model-test").checked;
  if (features.retrieval_comparison) payload.retrieval = byId("retrieval-mode").value;
  const version = signedInVersion;
  const result = await request("/ask", payload);
  if (version !== signedInVersion) return "";
  renderResult(result);
  return "";
});

function resultFacts(id, entries) {
  byId(id).replaceChildren(...entries.map(([label, value]) => {
    const group = document.createElement("div");
    group.append(node("dt", label), node("dd", value));
    return group;
  }));
}

function duration(ms) {
  if (!Number.isFinite(ms)) return "기록 없음";
  if (ms >= 1000) return `${durationNumber.format(ms / 1000)}초`;
  return `${durationNumber.format(ms)}ms`;
}

function renderEvidence(result) {
  const evidence = new Map([...result.answer, ...result.related_evidence].map(item => [item.citation.id, item]));
  const paragraphs = result.summary ?? [];
  const ids = [...new Set(paragraphs.map(part => part.source_id))];
  const hasSummary = paragraphs.length > 0 && ids.every(id => evidence.has(id));
  const cited = hasSummary ? ids.map(id => evidence.get(id)) : result.answer;
  const others = hasSummary ? [...evidence.values()].filter(item => !ids.includes(item.citation.id)) : result.related_evidence;
  const summaryText = byId("ai-summary-text");
  summaryText.replaceChildren();
  if (hasSummary) {
    for (const {text, source_id} of paragraphs) {
      const number = ids.indexOf(source_id) + 1;
      const ref = node("a", `[${number}]`, "citation-ref");
      ref.href = `#result-source-${number}`;
      ref.setAttribute("aria-label", `인용 근거 ${number}. ${evidence.get(source_id).citation.title}`);
      const paragraph = node("p", text);
      paragraph.append(" ", ref);
      summaryText.append(paragraph);
    }
  }
  byId("ai-summary").hidden = !hasSummary;
  byId("ai-summary-heading").textContent = result.answer_profile === "local" ? "로컬 AI 답변" : "클라우드 AI 요약";
  byId("result-message").hidden = hasSummary;
  byId("evidence-heading").hidden = !cited.length;
  byId("answer-list").replaceChildren(...cited.map((item, index) => sourceCard(item, index + 1)));
  byId("related-list").replaceChildren(...others.map(item => sourceCard(item)));
  byId("related").hidden = !others.length;
  const oldHighlights = hasSummary ? [] : result.highlights ?? [];
  byId("cloud-guidance-list").replaceChildren(...oldHighlights.map(item => sourceCard(item)));
  byId("cloud-guidance").hidden = !oldHighlights.length;
}

function renderResult(result, record) {
  displayedHistoryId = record?.id ?? null;
  byId("results-heading").textContent = record ? "저장된 검색 결과" : "검색 결과";
  byId("general-criteria-note").hidden = !result.general_criteria;
  const context = byId("history-result-context");
  context.hidden = !record;
  context.textContent = record ? `${record.question} · ${historyDate.format(new Date(record.searched_at))}` : "";
  byId("result-message").textContent = result.cloud_status === "unavailable"
    ? `${result.message} 클라우드 AI 정리를 사용할 수 없어 로컬 근거를 표시합니다.`
    : result.message;
  currentSearchSnapshot = record ? null : result.history_snapshot;
  const saveButton = byId("save-current-result");
  saveButton.hidden = !currentSearchSnapshot;
  saveButton.disabled = false;
  byId("result-history-actions").hidden = Boolean(record);
  byId("result-history-status").textContent = record ? "" : result.history_saved
    ? "내 검색 기록에 저장했습니다."
    : result.history_enabled
      ? "자동 저장에 실패했습니다. 이 결과를 직접 저장할 수 있습니다."
      : "자동 저장이 꺼져 있습니다. 필요한 결과만 직접 저장할 수 있습니다.";
  const info = result.search_info;
  const timing = info?.timing_ms;
  const searchedRegions = (result.searched_regions ?? [result.region])
    .map(region => regionNames[region]).filter(Boolean).join(" · ") || "기록 없음";
  const evidenceRegions = [...new Set(result.answer.map(item => regionNames[item.citation.region]).filter(Boolean))];
  resultFacts("result-summary", [
    evidenceRegions.length ? ["자료 적용 지역", evidenceRegions.join(" · ")] : ["검색 지역", searchedRegions],
    ["검색 방식", result.retrieval === "hybrid" ? "하이브리드 + 리랭킹" : "키워드 검색"],
    ["서버 응답 생성", duration(timing?.total)],
    ["클라우드 AI 보완", cloudLabels[result.cloud_status] ?? "기록 없음"],
  ]);
  const details = [
    ["자료 적용 기준일", result.as_of],
    ["확인한 근거", `직접 ${result.answer.length}건 · 관련 ${result.related_evidence.length}건`],
  ];
  if (evidenceRegions.length) details.unshift(["검색 지역", searchedRegions]);
  if (info) details.push(["검색 색인", `로컬 서버 · ${info.index_engine}`]);
  if (info?.embedding_model) details.push(["임베딩 모델", info.embedding_model]);
  if (info?.reranking_model) details.push(["리랭킹 모델", info.reranking_model]);
  if (timing) details.push(["로컬 검색·근거 정리", duration(timing.local)]);
  if (Number.isFinite(timing?.cloud)) details.push(["클라우드 보완 처리", duration(timing.cloud)]);
  if (result.prompt_version) details.push(["프롬프트 버전", result.prompt_version]);
  if (result.history_topic) details.push(["이전 질문에서 이어진 주제", result.history_topic]);
  if (result.care_profile_used) details.push(["개인 설정", "거주지역 또는 돌봄 대상 정보를 로컬 조회에 참고"]);
  resultFacts("result-details-list", details);
  byId("result-details").open = false;
  renderEvidence(result);
  byId("results").hidden = false;
  byId("results-heading").focus();
}

byId("save-current-result").addEventListener("click", async (event) => {
  const snapshot = currentSearchSnapshot;
  if (!snapshot) return;
  const version = signedInVersion;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await request("/history/save-result", { ...snapshot, consent_version: features.history_consent_version });
    if (version !== signedInVersion) return;
    if (currentSearchSnapshot === snapshot) {
      currentSearchSnapshot = null;
      button.hidden = true;
      byId("result-history-status").textContent = "내 검색 기록에 저장했습니다.";
    }
  } catch (error) {
    if (version === signedInVersion && currentSearchSnapshot === snapshot) {
      button.disabled = false;
      byId("result-history-status").textContent = error.message;
    }
  }
});

async function loadHistory(before = null) {
  const version = signedInVersion;
  const load = ++historyLoad;
  const more = byId("history-more");
  const params = new URLSearchParams(historyFilters);
  if (before !== null) params.set("before", before);
  more.disabled = true;
  byId("history-status").textContent = "검색 기록을 불러오는 중입니다.";
  try {
    const listing = await request(params.size ? `/history?${params}` : "/history");
    if (version !== signedInVersion || load !== historyLoad) return;
    if (before === null) byId("history-list").replaceChildren();
    for (const entry of listing.items) byId("history-list").append(historyRow(entry));
    const empty = byId("history-empty");
    empty.hidden = byId("history-list").children.length > 0;
    empty.textContent = historyFilters.size ? "조건에 맞는 검색 기록이 없습니다." : "저장된 검색 기록이 없습니다.";
    historyBefore = listing.next_before;
    more.hidden = !historyBefore;
    byId("history-status").textContent = "";
  } catch (error) {
    if (version === signedInVersion && load === historyLoad) {
      byId("history-status").textContent = error.message;
    }
  } finally {
    if (version === signedInVersion && load === historyLoad) more.disabled = false;
  }
}

function historyRow(entry) {
  const row = node("li", "", "history-entry");
  const open = node("button", entry.question, "quiet history-question");
  const remove = node("button", "삭제", "quiet");
  open.type = remove.type = "button";
  remove.setAttribute("aria-label", `검색 기록 삭제: ${entry.question}`);
  const summary = `${regionNames[entry.region]} · ${historyDate.format(new Date(entry.searched_at))}`;
  row.append(open, remove, node("p", entry.status === "answered" ? summary : `${summary} · 근거 부족`, "source-detail"));
  open.addEventListener("click", async () => {
    const version = signedInVersion;
    const read = ++historyRead;
    try {
      const record = await request(`/history/${entry.id}`);
      if (version === signedInVersion && read === historyRead) renderResult(record.result, record);
    } catch (error) {
      if (version === signedInVersion && read === historyRead) byId("history-status").textContent = error.message;
    }
  });
  remove.addEventListener("click", async () => {
    const version = signedInVersion;
    try {
      await request(`/history/${entry.id}`, undefined, "DELETE");
      if (version === signedInVersion) {
        if (displayedHistoryId === entry.id) byId("results").hidden = true;
        await loadHistory();
      }
    } catch (error) {
      if (version === signedInVersion) byId("history-status").textContent = error.message;
    }
  });
  return row;
}

function applyHistoryFilters(form) {
  historyRead++;
  displayedHistoryId = null;
  byId("results").hidden = true;
  byId("history-list").replaceChildren();
  byId("history-empty").hidden = true;
  byId("history-more").hidden = true;
  historyBefore = null;
  historyFilters = new URLSearchParams([...new FormData(form)]
    .map(([key, value]) => [key, value.trim()]).filter(([, value]) => value));
  loadHistory();
}

byId("history-filter").addEventListener("submit", (event) => {
  event.preventDefault();
  applyHistoryFilters(event.currentTarget);
});
byId("history-clear").addEventListener("click", () => {
  const form = byId("history-filter");
  form.reset();
  applyHistoryFilters(form);
});
byId("history-more").addEventListener("click", () => { if (historyBefore) loadHistory(historyBefore); });

async function loadHistorySettings() {
  const version = signedInVersion;
  try {
    const { enabled } = await request("/history/settings");
    if (version !== signedInVersion) return;
    byId("history-enabled").checked = enabled;
    byId("history-enabled").disabled = false;
  } catch (error) {
    if (version === signedInVersion) byId("settings-history-status").textContent = error.message;
  }
}

byId("history-enabled").addEventListener("change", async (event) => {
  const control = event.target;
  const enabled = control.checked;
  if (!enabled && !window.confirm("검색 기록 저장을 끄고 저장된 기록을 모두 삭제할까요?")) {
    control.checked = true;
    return;
  }
  const version = signedInVersion;
  control.disabled = true;
  try {
    await request("/history", { enabled, consent_version: features.history_consent_version });
    if (version === signedInVersion) {
      byId("settings-history-status").textContent = enabled ? "자동 저장을 켰습니다." : "자동 저장을 끄고 검색 기록을 삭제했습니다.";
    }
  } catch (error) {
    if (version === signedInVersion) {
      control.checked = !enabled;
      byId("settings-history-status").textContent = error.message;
    }
  } finally {
    if (version === signedInVersion) control.disabled = false;
  }
});

bindForm("memory-form", "memory-status", "기본 지역을 저장하는 중입니다.", async () => {
  const version = signedInVersion;
  const result = await request("/memory", {
    region: byId("memory-region").value,
    consent_version: features.region_consent_version,
  });
  if (version !== signedInVersion) return "";
  byId("region").value = result.region;
  await saveSearchPreferences({ region: result.region });
  if (version !== signedInVersion) return "";
  byId("memory-consent").checked = false;
  byId("forget-memory").hidden = false;
  return "기본 검색 지역을 저장했습니다.";
});

byId("forget-memory").addEventListener("click", async () => {
  const version = signedInVersion;
  try {
    await request("/memory", undefined, "DELETE");
    if (version !== signedInVersion) return;
    byId("forget-memory").hidden = true;
    byId("memory-form").reset();
    byId("region").value = "national";
    await saveSearchPreferences({ region: null });
    if (version !== signedInVersion) return;
    byId("memory-status").textContent = "저장한 기본 지역을 삭제했습니다.";
  } catch (error) {
    if (version === signedInVersion) byId("memory-status").textContent = error.message;
  }
});

bindForm("passage-form", "passage-status", "인덱스를 조회 중입니다.", async (form) => {
  const version = signedInVersion;
  const query = new URLSearchParams(new FormData(form));
  const result = await request(`/admin/passages?${query}`);
  if (version !== signedInVersion) return "";
  byId("passage-list").replaceChildren(...result.passages.map(item => sourceCard(item)));
  if (result.has_more) return "상위 30개 자료입니다. 검색어를 입력해 범위를 좁힐 수 있습니다.";
  return result.passages.length ? `${result.passages.length}개 자료를 찾았습니다.` : "해당하는 자료가 없습니다.";
});

async function loadPrivateSettings(version) {
  try {
    const [settings, { profiles }] = await Promise.all([request("/user-settings"), request("/care-profiles")]);
    if (version !== signedInVersion) return;
    byId("settings-residence").value = settings.residence;
    byId("settings-emails").value = settings.emails.join("\n");
    byId("settings-telegram").value = settings.telegram.join("\n");
    renderCareProfiles(profiles);
  } catch (error) {
    if (version === signedInVersion) byId("contact-settings-status").textContent = error.message;
  }
}

bindForm("contact-settings-form", "contact-settings-status", "설정을 저장하는 중입니다.", async () => {
  const lines = (id) => byId(id).value.split("\n").map((line) => line.trim()).filter(Boolean);
  const settings = await request("/user-settings", {
    residence: byId("settings-residence").value,
    emails: lines("settings-emails"),
    telegram: lines("settings-telegram"),
  });
  byId("settings-residence").value = settings.residence;
  byId("settings-emails").value = settings.emails.join("\n");
  byId("settings-telegram").value = settings.telegram.join("\n");
  return "계정에 저장했습니다.";
});

function resetCareProfile() {
  byId("care-profile-form").reset();
  byId("care-profile-id").value = "";
}

function renderCareProfiles(profiles) {
  byId("care-profile-list").replaceChildren(...profiles.map((profile, index) => {
    const row = node("li", "", "history-entry");
    const edit = node("button", profile.name, "quiet history-question");
    const remove = node("button", "삭제", "quiet");
    edit.type = remove.type = "button";
    const actions = node("div", "", "care-profile-actions");
    if (index === 0) {
      actions.append(node("span", "기본 대상", "source-detail"));
    } else {
      const makeDefault = node("button", "기본 대상으로 지정", "quiet");
      makeDefault.type = "button";
      makeDefault.addEventListener("click", async () => {
        const version = signedInVersion;
        makeDefault.disabled = true;
        try {
          await request("/care-profiles/default", { id: profile.id });
          const updated = await request("/care-profiles");
          if (version !== signedInVersion) return;
          renderCareProfiles(updated.profiles);
          byId("care-profile-status").textContent = "기본 돌봄 대상을 변경했습니다.";
        } catch (error) {
          if (version === signedInVersion) byId("care-profile-status").textContent = error.message;
        } finally {
          makeDefault.disabled = false;
        }
      });
      actions.append(makeDefault);
    }
    actions.append(remove);
    edit.addEventListener("click", () => {
      const form = byId("care-profile-form");
      resetCareProfile();
      byId("care-profile-id").value = profile.id;
      for (const [key, value] of Object.entries(profile)) {
        if (key !== "id") form.elements.namedItem(key).value = value ?? "";
      }
      form.elements.namedItem("name").focus();
    });
    remove.addEventListener("click", async () => {
      if (!window.confirm("이 돌봄 대상자의 저장 정보를 삭제할까요?")) return;
      const version = signedInVersion;
      try {
        await request(`/care-profiles/${profile.id}`, undefined, "DELETE");
        if (version !== signedInVersion) return;
        if (byId("care-profile-id").value === profile.id) resetCareProfile();
        renderCareProfiles((await request("/care-profiles")).profiles);
      } catch (error) {
        if (version === signedInVersion) byId("care-profile-status").textContent = error.message;
      }
    });
    row.append(edit, actions);
    return row;
  }));
}

byId("new-care-profile").addEventListener("click", resetCareProfile);
bindForm("care-profile-form", "care-profile-status", "돌봄 대상자를 저장하는 중입니다.", async (form) => {
  const values = Object.fromEntries(new FormData(form));
  const path = byId("care-profile-id").value ? `/care-profiles/${byId("care-profile-id").value}` : "/care-profiles";
  await request(path, { ...values, age: values.age === "" ? null : Number(values.age),
    consent_version: features.care_consent_version });
  resetCareProfile();
  renderCareProfiles((await request("/care-profiles")).profiles);
  return "돌봄 대상자를 저장했습니다.";
});

function toggleOllamaField() {
  const local = byId("answer-model-profile").value === "local";
  byId("ollama-model-field").hidden = !local;
  byId("model-settings-form").elements.ollama.required = local;
}

function renderModelSettings(config) {
  const form = byId("model-settings-form");
  form.elements.profile.value = config.profile === "implementation" ? "test" : config.profile;
  form.elements.ollama.value = config.ollama;
  form.elements.profile.querySelector('option[value="test"]').disabled = !config.cloud_available;
  byId("model-settings-detail").textContent = config.cloud_available
    ? `클라우드 보완 모델 ${config.cloud_model} · temperature 0`
    : "클라우드 인증 설정이 필요합니다.";
  toggleOllamaField();
}

async function loadModelSettings(version) {
  try {
    const config = await request("/admin/model-settings");
    if (version === signedInVersion) renderModelSettings(config);
  } catch (error) {
    if (version === signedInVersion) byId("model-settings-status").textContent = error.message;
  }
}

byId("answer-model-profile").addEventListener("change", toggleOllamaField);
bindForm("model-settings-form", "model-settings-status", "답변 모델 설정을 저장하는 중입니다.", async (form) => {
  const config = await request("/admin/model-settings", Object.fromEntries(new FormData(form)));
  renderModelSettings(config);
  return "다음 검색부터 적용됩니다.";
});

async function loadAnswerPrompt(version) {
  try {
    const settings = await request("/admin/answer-prompt");
    if (version !== signedInVersion) return;
    answerPromptSettings = settings;
    byId("answer-guidance").value = settings.guidance;
    byId("prompt-evidence-rules").textContent = settings.evidence_rules;
    for (const control of byId("answer-prompt-form").elements) control.disabled = false;
  } catch (error) {
    if (version === signedInVersion) byId("answer-prompt-status").textContent = error.message;
  }
}

byId("default-answer-guidance").addEventListener("click", () => {
  byId("answer-guidance").value = answerPromptSettings.default_guidance;
  byId("answer-prompt-status").textContent = "기본 지침을 불러왔습니다. 적용하려면 저장하세요.";
});

bindForm("answer-prompt-form", "answer-prompt-status", "답변 지침을 저장하는 중입니다.", async (form) => {
  const version = signedInVersion;
  const settings = await request("/admin/answer-prompt", {
    guidance: form.elements.guidance.value, version: answerPromptSettings.version,
  });
  if (version !== signedInVersion) return "";
  answerPromptSettings = settings;
  return "저장했습니다. 다음 AI 답변부터 적용됩니다.";
});

async function refreshSourceDrafts(selected = "") {
  const version = signedInVersion;
  try {
    const { drafts } = await request("/admin/source-drafts");
    if (version !== signedInVersion) return;
    const options = drafts.map(({ id, filename }) => new Option(filename, id));
    const select = byId("source-list");
    select.replaceChildren(new Option("원문을 선택하세요", ""), ...options);
    select.value = selected;
  } catch (error) {
    if (version === signedInVersion) byId("source-list-status").textContent = error.message;
  }
}

function reviewField(label, input) {
  const field = node("label", label);
  field.append(input);
  return field;
}

function renderSourceDraft(draft, { focus = true } = {}) {
  activeSourceDraft = draft.id;
  const form = byId("source-review-form");
  form.reset();
  const title = byId("source-review-title");
  title.textContent = draft.filename;
  byId("source-original").href = `/api/v1/admin/source-drafts/${draft.id}/original`;
  byId("source-warning").textContent = draft.warning ?? "";
  for (const [name, value] of Object.entries(draft.metadata)) {
    form.elements.namedItem(name).value = value ?? "";
  }
  if (!form.elements.title.value) form.elements.title.value = draft.filename.replace(/\.[^.]+$/, "").slice(0, 500);
  if (!form.elements.checked_on.value) {
    form.elements.checked_on.value = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul" }).format(new Date());
  }
  byId("source-chunks").replaceChildren(...draft.chunks.map((chunk) => {
    const section = node("div", "", "card source-chunk");
    section.dataset.number = chunk.number;
    const check = document.createElement("input");
    check.type = "checkbox";
    check.disabled = chunk.indexed;
    const choice = reviewField(chunk.indexed ? `단락 ${chunk.number} · 색인 완료` : `단락 ${chunk.number} 추가 승인`, check);
    choice.className = "confirm";
    const locator = document.createElement("input");
    locator.type = "text";
    locator.maxLength = 500;
    locator.value = chunk.locator;
    locator.readOnly = chunk.indexed;
    const body = document.createElement("textarea");
    body.value = chunk.body;
    body.rows = 4;
    body.maxLength = 6000;
    body.readOnly = chunk.indexed;
    section.append(choice, reviewField("원문 위치", locator), reviewField("본문", body));
    return section;
  }));
  byId("apply-new-chunks").hidden = draft.chunks.every((chunk) => chunk.indexed);
  form.hidden = false;
  if (focus) title.focus();
}

bindForm("source-upload-form", "source-upload-status", "원문을 보관하고 본문을 추출하는 중입니다.", async (form) => {
  const file = byId("source-file").files[0];
  if (file.size > 20 * 1024 * 1024) throw new Error("20MB 이하의 파일을 선택하세요.");
  const version = signedInVersion;
  const params = new URLSearchParams({ filename: file.name });
  const draft = await request(`/admin/source-drafts?${params}`, file);
  if (version !== signedInVersion) return "";
  form.reset();
  renderSourceDraft(draft);
  await refreshSourceDrafts(draft.id);
  return "원문을 저장했습니다. 아래에서 단락을 검토하세요.";
});

bindForm("source-list-form", "source-list-status", "검토 자료를 불러오는 중입니다.", async () => {
  const version = signedInVersion;
  const draft = await request(`/admin/source-drafts/${byId("source-list").value}`);
  if (version === signedInVersion) {
    byId("source-review-status").textContent = "";
    renderSourceDraft(draft);
  }
  return "";
});

bindForm("source-review-form", "source-review-status", "승인한 단락을 색인에 추가하는 중입니다.", async (form) => {
  const chunks = [...byId("source-chunks").children]
    .filter((section) => section.querySelector('input[type="checkbox"]').checked)
    .map((section) => ({
      number: Number(section.dataset.number),
      locator: section.querySelector('input[type="text"]').value,
      body: section.querySelector("textarea").value,
    }));
  if (!chunks.length) throw new Error("색인에 추가할 단락을 선택하세요.");
  const metadata = Object.fromEntries([...new FormData(form)].map(([name, value]) => [name, value.trim() || null]));
  const version = signedInVersion;
  const draftId = activeSourceDraft;
  const result = await request(`/admin/source-drafts/${draftId}`, { metadata, chunks });
  if (version !== signedInVersion || activeSourceDraft !== draftId) return "";
  renderSourceDraft(result.draft, { focus: false });
  return result.indexed ? `새 단락 ${result.indexed}건을 색인에 추가했습니다.` : "이미 적용한 단락입니다.";
});

bindForm("publish-form", "publish-status", "검토 상태를 확인하고 색인을 생성 중입니다.", async (form) => {
  const file = byId("corpus").files[0];
  if (file.size > 4 * 1024 * 1024) throw new Error("4MB 이하의 JSON 파일을 선택하세요.");
  const result = await request("/admin/corpus", JSON.parse(await file.text()));
  form.reset();
  return `${result.indexed}건을 적용했습니다.`;
});

document.querySelector(".example-grid").addEventListener("click", (event) => {
  const example = event.target.closest("button[data-question]");
  if (!example) return;
  const region = byId("region");
  if (example.dataset.region && example.dataset.region !== region.value) {
    region.value = example.dataset.region;
    saveSearchPreferences({ region: region.value });
  }
  byId("question").value = example.dataset.question;
  byId("question").focus();
});

byId("logout").addEventListener("click", async () => {
  try {
    await pendingPreferences;
    await request("/logout", undefined, "POST");
    showUser(null);
    byId("email").focus();
  } catch (error) {
    if (error.status === 401) showUser(null);
    else byId("app-status").textContent = error.message;
  }
});

request("/me").then(({ user, features }) => showUser(user, features)).catch((error) => {
  showUser(null);
  if (error.status !== 401) byId("app-status").textContent = error.message;
});
