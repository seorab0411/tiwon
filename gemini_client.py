"""Gemini API 호출만 담당 (google-genai 라이브러리).

한 모델이 붐비거나(503) 한도가 차면(429) 예비 모델로 자동으로 넘어간다.
"""
import os
import time

TIMEOUT_MS = 20_000          # 모델 하나당 최대 20초
TOTAL_BUDGET_S = 45          # 상담 1번에 AI를 기다리는 최대 시간 (화면은 70초에 포기, gunicorn은 150초)
DEFAULT_MODEL = "gemini-3.5-flash-lite"   # 2026-11-30 확인: 빠르고(1~2초) 덜 붐빔
DEFAULT_FALLBACKS = "gemini-3.1-flash-lite,gemini-3.8-flash"
MAX_MODELS = 3

_client = None


class AIQuotaError(Exception):
    """모든 모델의 무료 사용 한도 초과 (429)"""


class AIUnavailableError(Exception):
    """키 없음·네트워크 오류·서버 혼잡·빈 응답 등"""


def model_name():
    return os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def model_candidates():
    """먼저 쓸 모델 + 예비 모델 (중복 없이 최대 3개)"""
    fallbacks = os.environ.get("GEMINI_FALLBACK_MODELS", DEFAULT_FALLBACKS)
    names = [model_name()] + [m.strip() for m in fallbacks.split(",")]
    result = []
    for name in names:
        if name and name not in result:
            result.append(name)
    return result[:MAX_MODELS]


def _get_client():
    global _client
    if _client is None:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise AIUnavailableError("GEMINI_API_KEY가 설정되지 않았어요.")
        try:
            from google import genai
            from google.genai import types
        except Exception as e:  # 라이브러리 설치 문제
            raise AIUnavailableError(f"google-genai 불러오기 실패: {e}") from e
        options = _http_options(types)
        try:
            _client = genai.Client(api_key=key, http_options=options) if options else genai.Client(api_key=key)
        except Exception:
            _client = genai.Client(api_key=key)  # 시간 제한 옵션을 못 쓰는 버전 대비
    return _client


def _http_options(types):
    """시간 제한 + 라이브러리 자체 재시도 끄기.

    google-genai는 버전에 따라 503·429가 나면 알아서 최대 5번까지(최대 60초씩 쉬면서) 다시 보낸다.
    그러면 모델 하나에 2분 넘게 걸려 화면이 'AI 판단 중'에서 멈춘 것처럼 보인다.
    예비 모델로 넘어가는 건 우리 코드가 하므로 라이브러리 재시도는 1번(=재시도 없음)으로 둔다.
    """
    try:
        retry_cls = getattr(types, "HttpRetryOptions", None)
        if retry_cls is not None:
            return types.HttpOptions(timeout=TIMEOUT_MS, retry_options=retry_cls(attempts=1))
        return types.HttpOptions(timeout=TIMEOUT_MS)
    except Exception:
        return None  # 옵션을 못 쓰는 오래된 버전



def _status_code(e):
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if code is None:
        return None
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def _is_quota_error(e):
    return _status_code(e) == 429 or "RESOURCE_EXHAUSTED" in str(e)


def _should_try_next_model(e):
    """다른 모델로 바꾸면 될 수도 있는 오류: 혼잡(5xx), 한도(429), 없는 모델(404), 시간 초과"""
    code = _status_code(e)
    text = str(e)
    if code is not None and (code >= 500 or code in (404, 429)):
        return True
    return any(word in text for word in ("UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded",
                                         "high demand", "timed out", "Timeout", "NOT_FOUND"))


def _log(message):
    print(f"[Gemini] {message}", flush=True)  # Render Logs에 남는다


def ask(prompt, image_bytes=None, image_mime=None, deadline=None):
    """프롬프트(+사진)를 보내고 응답 글을 돌려준다.

    deadline: time.monotonic() 기준 이 시각이 지나면 다음 모델을 시도하지 않는다.
    """
    client = _get_client()
    from google.genai import types

    contents = [prompt]
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type=image_mime))
    config = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.4)

    errors = []
    started = time.monotonic()
    if deadline is None:
        deadline = started + TOTAL_BUDGET_S
    for name in model_candidates():
        if time.monotonic() >= deadline:
            _log(f"시간 초과로 {name}는 건너뜀 (지금까지 {time.monotonic() - started:.1f}초)")
            errors.append(AIUnavailableError("시간 초과"))
            break
        t0 = time.monotonic()
        try:
            response = client.models.generate_content(model=name, contents=contents, config=config)
        except Exception as e:
            first_line = str(e).splitlines()[0][:300]
            _log(f"{name} 실패 ({time.monotonic() - t0:.1f}초): {first_line}")
            errors.append(e)
            if _should_try_next_model(e):
                continue
            raise AIUnavailableError(first_line) from e

        text = getattr(response, "text", None)
        if text:
            _log(f"{name} 응답 ({time.monotonic() - t0:.1f}초)")
            return text
        _log(f"{name} 빈 응답 ({time.monotonic() - t0:.1f}초)")
        errors.append(AIUnavailableError("빈 응답"))

    if errors and all(_is_quota_error(e) for e in errors):
        raise AIQuotaError("모든 모델의 무료 한도를 다 썼어요.")
    raise AIUnavailableError("모든 모델이 응답하지 않았어요.")
