// 서버 API 호출 공통 함수: 결과를 { ok, status, data, message } 로 돌려준다
// body가 FormData(사진 업로드)면 그대로, 객체면 JSON으로 보낸다
// timeoutMs를 주면 그 시간이 지나도 답이 없을 때 기다리기를 멈추고 오류로 돌려준다
async function apiRequest(method, url, body, timeoutMs) {
  const headers = { "X-Requested-With": "fetch" };
  const controller = timeoutMs && window.AbortController ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  let payload;
  if (body instanceof FormData) {
    payload = body;  // 브라우저가 Content-Type을 알아서 붙인다
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  try {
    const response = await fetch(url, {
      method: method,
      headers: headers,
      body: payload,
      credentials: "same-origin",
      signal: controller ? controller.signal : undefined,
    });
    let data = null;
    try {
      data = await response.json();
    } catch (e) {
      data = null;
    }
    if (response.ok) {
      return { ok: true, status: response.status, data: data, message: "" };
    }
    if (response.status === 401 && !url.startsWith("/api/auth/")) {
      window.location.href = "/login";  // 로그인이 풀리면 로그인 화면으로
    }
    const message = data && data.error ? data.error.message : "오류가 생겼어요. 잠시 후 다시 시도해 주세요.";
    return { ok: false, status: response.status, data: data, message: message };
  } catch (e) {
    if (e && e.name === "AbortError") {
      return { ok: false, status: 0, data: null, message: "AI가 너무 오래 걸려요. 잠시 후 다시 시도해 주세요." };
    }
    return { ok: false, status: 0, data: null, message: "서버에 연결하지 못했어요. 인터넷 연결을 확인해 주세요." };
  } finally {
    if (timer) clearTimeout(timer);
  }
}

// 금액 표시: 350000 → "350,000원"
function won(n) {
  return Number(n || 0).toLocaleString("ko-KR") + "원";
}

// 로그아웃 버튼 (로그인한 화면에만 있음)
const logoutButton = document.getElementById("logout-btn");
if (logoutButton) {
  logoutButton.addEventListener("click", async () => {
    await apiRequest("POST", "/api/auth/logout");
    window.location.href = "/login";
  });
}

// ---------- 화면 전환: 나갈 때 살짝 흐려진 뒤 이동 ----------
const REDUCE_MOTION = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
function go(url) {
  if (REDUCE_MOTION) {
    window.location.href = url;
    return;
  }
  document.body.classList.add("leaving");
  setTimeout(() => { window.location.href = url; }, 150);
}
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[data-nav]");
  if (!link || event.defaultPrevented || event.button !== 0) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  if (link.pathname === window.location.pathname) {  // 지금 화면 탭을 또 누르면 그대로
    event.preventDefault();
    return;
  }
  event.preventDefault();
  go(link.href);
});
// 뒤로 가기로 돌아왔을 때(브라우저가 화면을 기억해 둔 경우) 흐려진 상태 풀기
window.addEventListener("pageshow", () => document.body.classList.remove("leaving"));

// ---------- 금액 입력: 숫자 키패드 + 자동 쉼표 ----------
function moneyValue(input) {
  return input.value.replace(/[^0-9]/g, "");
}
function formatMoneyInput(input) {
  const digits = moneyValue(input).replace(/^0+(?=\d)/, "").slice(0, 10);
  input.value = digits ? Number(digits).toLocaleString("ko-KR") : "";
}
function bindMoneyInputs(root) {
  (root || document).querySelectorAll("input[data-money]").forEach((input) => {
    if (input.dataset.moneyBound) return;
    input.dataset.moneyBound = "1";
    input.setAttribute("inputmode", "numeric");
    input.setAttribute("autocomplete", "off");
    formatMoneyInput(input);
    input.addEventListener("input", () => formatMoneyInput(input));
  });
}
bindMoneyInputs();
