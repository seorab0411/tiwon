"""구매 상담·결과 기록·상담 기록·절약 현황 (기능 F-03 ~ F-08)"""
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, jsonify, request
from sqlalchemy import func

import gemini_client
from ai_talk import (CHAT_REASON, build_analysis_prompt, build_chat_prompt,
                     parse_analysis_response, parse_chat_response, validate_chat_input,
                     weekday_of)
from auth import api_login_required
from consult_logic import (MAX_IMAGE_BYTES, NAG_DAYS, AIResponseError, apply_guards,
                           build_prompt, compute_outcomes, daily_saving_target,
                           days_left_in_month, detect_image_mime, goal_progress,
                           hidden_overspend, month_range_utc, parse_ai_response, to_kst,
                           usage_pct, validate_consult_input)
from errors import api_error
from models import DECISIONS, Consult, db
from validators import to_int, today_kst

bp = Blueprint("consults_api", __name__)

AI_ATTEMPTS = 2  # 응답 형식이 깨지면 1번 더 요청


# ---------- 조회 도우미 ----------

def _amount():
    """실제 결제 금액이 있으면 그것, 없으면 상담 때 가격"""
    return func.coalesce(Consult.actual_price, Consult.price)


def _in_month(query, start, end):
    return query.filter(Consult.created_at >= start, Consult.created_at < end)


def _spent(user_id, start, end):
    q = db.session.query(func.coalesce(func.sum(_amount()), 0)).filter(
        Consult.user_id == user_id, Consult.decision == "BOUGHT")
    return int(_in_month(q, start, end).scalar() or 0)


def _saved_total(user_id):
    q = db.session.query(func.coalesce(func.sum(_amount()), 0)).filter(
        Consult.user_id == user_id, Consult.decision == "SKIPPED")
    return int(q.scalar() or 0)


def _by_category(user_id, start, end):
    q = db.session.query(Consult.category, func.count(Consult.id), func.sum(_amount())).filter(
        Consult.user_id == user_id, Consult.decision == "BOUGHT")
    rows = _in_month(q, start, end).group_by(Consult.category).all()
    stats = [{"category": c, "count": int(n), "amount": int(a or 0)} for c, n, a in rows]
    return sorted(stats, key=lambda s: s["amount"], reverse=True)


def _recent_window():
    """꼽주기용 최근 NAG_DAYS일 범위 (UTC)"""
    end = datetime.now(timezone.utc)
    return end - timedelta(days=NAG_DAYS), end


def _recent_bought(user_id, start, end, limit=5):
    q = Consult.query.filter(Consult.user_id == user_id, Consult.decision == "BOUGHT")
    rows = _in_month(q, start, end).order_by(Consult.created_at.desc()).limit(limit).all()
    return [{"date": to_kst(c.created_at).date().isoformat(), "item_name": c.item_name,
             "price": c.actual_price if c.actual_price is not None else c.price,
             "category": c.category} for c in rows]


def consult_to_dict(c):
    created = to_kst(c.created_at)
    decided = to_kst(c.decided_at)
    return {
        "consult_id": c.id,
        "input_type": c.input_type,
        "item_name": c.item_name,
        "price": c.price,
        "category": c.category,
        "verdict": c.verdict,
        "reason": c.reason,
        "alternatives": list(c.alternatives or []),
        "delay_days": c.delay_days,
        "decision": c.decision,
        "actual_price": c.actual_price,
        "created_at": created.isoformat() if created else None,
        "decided_at": decided.isoformat() if decided else None,
        "source": "chat" if c.reason == CHAT_REASON else "consult",  # AI 대화로 기록했는지
    }


# ---------- F-03~05 구매 상담 ----------

@bp.post("/api/consults")
@api_login_required
def create_consult():
    # 다른 사이트의 폼이 몰래 보내는 요청 차단 (fetch로만 붙일 수 있는 머리글)
    if request.headers.get("X-Requested-With") != "fetch":
        return api_error(400, "INVALID_INPUT", "잘못된 요청이에요.")

    setting = g.user.setting
    focus = g.user.focus_map()
    if setting is None or not focus:
        return api_error(409, "SETTINGS_REQUIRED", "먼저 예산·목표와 줄이고 싶은 지출을 설정해 주세요.")

    text, price, errors = validate_consult_input(request.form.get("text"),
                                                 request.form.get("price"))
    if errors:
        return api_error(400, "INVALID_INPUT", errors[0])

    image_bytes = image_mime = None
    upload = request.files.get("image")
    if upload is not None and upload.filename:
        image_bytes = upload.read(MAX_IMAGE_BYTES + 1)
        if len(image_bytes) > MAX_IMAGE_BYTES:
            return api_error(413, "IMAGE_TOO_LARGE", "사진은 5MB 이하만 올릴 수 있어요.")
        image_mime = detect_image_mime(image_bytes)
        if image_mime is None:
            return api_error(400, "INVALID_INPUT", "사진은 jpg, png, webp 파일만 올릴 수 있어요.")

    if not text and image_bytes is None:
        return api_error(400, "INVALID_INPUT", "사진을 찍거나 상담 내용을 적어 주세요.")

    # 숫자 계산은 코드가 먼저 한다
    _, month_start, month_end = month_range_utc()
    recent_start, recent_end = _recent_window()
    today = today_kst()
    spent = _spent(g.user.id, month_start, month_end)
    remaining = setting.monthly_budget - spent
    daily = daily_saving_target(setting.goal_amount, setting.goal_deadline, today)
    recent_stats = _by_category(g.user.id, recent_start, recent_end)
    month_stats = _by_category(g.user.id, month_start, month_end)

    prompt = build_prompt(
        tone=setting.tone, setting=setting, focus=focus, remaining_budget=remaining,
        daily_target=daily, recent_stats=recent_stats,
        recent_items=_recent_bought(g.user.id, recent_start, recent_end),
        text=text, price=price, has_image=image_bytes is not None, today=today, spent=spent,
    )

    result = None
    deadline = time.monotonic() + gemini_client.TOTAL_BUDGET_S  # 답변 형식 재요청까지 합쳐 최대 45초
    for _attempt in range(AI_ATTEMPTS):
        if _attempt > 0 and time.monotonic() >= deadline:
            break
        try:
            raw = gemini_client.ask(prompt, image_bytes, image_mime, deadline=deadline)
        except gemini_client.AIQuotaError as e:
            print(f"[상담] AI 한도 초과: {e}", flush=True)
            return api_error(429, "AI_QUOTA_EXCEEDED",
                             "오늘 AI 상담 한도를 다 썼어요. 내일 다시 시도해 주세요.")
        except gemini_client.AIUnavailableError as e:
            print(f"[상담] AI 응답 없음: {e}", flush=True)
            return api_error(503, "AI_UNAVAILABLE",
                             "AI 사용자가 몰려서 응답하지 않아요. 잠시 후 다시 시도해 주세요.")
        try:
            result = parse_ai_response(raw)
            break
        except AIResponseError as e:
            print(f"[상담] AI 답변 형식 오류: {e} / 앞부분: {str(raw)[:120]!r}", flush=True)
            continue
    if result is None:
        return api_error(503, "AI_UNAVAILABLE", "AI 답변을 이해하지 못했어요. 다시 시도해 주세요.")

    if not result["recognized"]:
        return api_error(422, "ITEM_NOT_RECOGNIZED",
                         "무엇을 사려는지 알아보지 못했어요. 상품명과 가격을 글로 적어 주세요.")

    final_price = price if price is not None else result["price"]
    if final_price is None:
        return api_error(422, "PRICE_REQUIRED", "가격을 알아보지 못했어요. 가격을 직접 입력해 주세요.")

    category = result["category"]
    is_focus = category in focus
    limit = focus.get(category) if is_focus else None
    outcomes = compute_outcomes(final_price, setting.monthly_budget, spent, _saved_total(g.user.id),
                                setting.goal_amount, daily, today)
    guards = apply_guards(result, final_price, limit, outcomes["band"])

    consult = Consult(
        user_id=g.user.id,
        input_type="IMAGE" if image_bytes is not None else "TEXT",
        item_name=result["item_name"],
        price=final_price,
        category=category,
        verdict=result["verdict"],
        reason=result["reason"],
        alternatives=result["alternatives"],
        delay_days=outcomes["delay_days"],
    )
    db.session.add(consult)
    db.session.commit()

    # 꼽주기: 내가 줄이겠다고 고른 지출이면, 최근 14일 같은 종류 구매를 코드가 직접 센 값
    nag = None
    if is_focus:
        same = next((st for st in recent_stats if st["category"] == category), None)
        if same and same["count"] > 0:
            nag = {"days": NAG_DAYS, "count": same["count"], "amount": same["amount"]}

    body = consult_to_dict(consult)
    body.update(outcomes)
    body.update({
        "message": result["message"],
        "price_source": "user" if price is not None else "ai",  # 가격을 사용자가 적었는지, AI가 읽었는지
        "is_focus": is_focus,
        "nag": nag,
        "limit": ({"amount": limit, "over_by": final_price - limit}
                  if limit is not None and "limit" in guards else None),
        "hidden_alert": hidden_overspend(category, focus, recent_stats, month_stats,
                                         setting.monthly_budget),
        "guards": guards,
    })
    return jsonify(body), 201


# ---------- F-06 결과 기록 ----------

@bp.patch("/api/consults/<int:consult_id>/decision")
@api_login_required
def record_decision(consult_id):
    consult = db.session.get(Consult, consult_id)
    if consult is None or consult.user_id != g.user.id:  # 남의 기록은 없는 것처럼
        return api_error(404, "NOT_FOUND", "상담 기록을 찾을 수 없어요.")

    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict) or data.get("decision") not in DECISIONS:
        return api_error(400, "INVALID_INPUT", "decision은 BOUGHT 또는 SKIPPED여야 해요.")

    actual_price = None
    if data.get("actual_price") not in (None, ""):
        actual_price = to_int(data.get("actual_price"))
        if actual_price is None or actual_price < 0:
            return api_error(400, "INVALID_INPUT", "실제 가격은 0원 이상 숫자로 입력해 주세요.")

    consult.decision = data["decision"]
    consult.actual_price = actual_price
    consult.decided_at = datetime.now(timezone.utc)
    db.session.commit()
    return jsonify(consult_to_dict(consult))


# ---------- F-08 상담 기록 / F-07 절약 현황 ----------

def _month_from_args():
    try:
        return month_range_utc(request.args.get("month"))
    except ValueError:
        return None


@bp.get("/api/consults")
@api_login_required
def list_consults():
    month = _month_from_args()
    if month is None:
        return api_error(400, "INVALID_INPUT", "month는 YYYY-MM 형식이어야 해요.")
    label, start, end = month
    q = _in_month(Consult.query.filter(Consult.user_id == g.user.id), start, end)
    rows = q.order_by(Consult.created_at.desc(), Consult.id.desc()).all()
    return jsonify({"month": label, "consults": [consult_to_dict(c) for c in rows]})


@bp.get("/api/summary")
@api_login_required
def summary():
    setting = g.user.setting
    if setting is None:
        return api_error(409, "SETTINGS_REQUIRED", "먼저 예산·목표를 설정해 주세요.")
    month = _month_from_args()
    if month is None:
        return api_error(400, "INVALID_INPUT", "month는 YYYY-MM 형식이어야 해요.")
    label, start, end = month
    spent = _spent(g.user.id, start, end)
    saved = _saved_total(g.user.id)
    return jsonify({
        "month": label,
        "monthly_budget": setting.monthly_budget,
        "spent": spent,
        "remaining_budget": setting.monthly_budget - spent,
        "saved_total": saved,
        "goal_name": setting.goal_name,
        "goal_amount": setting.goal_amount,
        "goal_progress": goal_progress(saved, setting.goal_amount),
        "by_category": _by_category(g.user.id, start, end),
    })


# ---------- AI와 대화하기 · AI 소비 분석 ----------

def _items(user_id, start, end, decision, limit):
    q = Consult.query.filter(Consult.user_id == user_id, Consult.decision == decision)
    rows = _in_month(q, start, end).order_by(Consult.created_at.desc()).limit(limit).all()
    items = []
    for c in rows:
        day = to_kst(c.created_at).date()
        items.append({"date": day.isoformat(), "weekday": weekday_of(day), "item_name": c.item_name,
                      "price": c.actual_price if c.actual_price is not None else c.price,
                      "category": c.category})
    return items


def _user_context(user, setting):
    """AI에게 줄 사용자 상황 (숫자는 전부 코드가 DB에서 계산)"""
    today = today_kst()
    _, month_start, month_end = month_range_utc()
    recent_start, recent_end = _recent_window()
    spent = _spent(user.id, month_start, month_end)
    remaining = setting.monthly_budget - spent
    days_left = days_left_in_month(today)
    saved = _saved_total(user.id)
    return {
        "today": today.isoformat(),
        "days_left": days_left,
        "monthly_budget": setting.monthly_budget,
        "spent": spent,
        "usage": usage_pct(spent, setting.monthly_budget),
        "remaining": remaining,
        "per_day": max(remaining, 0) // days_left,
        "goal_name": setting.goal_name,
        "goal_amount": setting.goal_amount,
        "goal_deadline": setting.goal_deadline.isoformat(),
        "saved_total": saved,
        "goal_progress": goal_progress(saved, setting.goal_amount),
        "daily_target": round(daily_saving_target(setting.goal_amount, setting.goal_deadline, today)),
        "focus": user.focus_map(),
        "month_stats": _by_category(user.id, month_start, month_end),
        "recent_bought": _items(user.id, recent_start, recent_end, "BOUGHT", 8),
        "recent_skipped": _items(user.id, recent_start, recent_end, "SKIPPED", 5),
    }


def _ask_ai(prompt, parser, label):
    """Gemini 호출 + 형식 검사. (결과, None) 또는 (None, 오류 응답)"""
    deadline = time.monotonic() + gemini_client.TOTAL_BUDGET_S
    for attempt in range(AI_ATTEMPTS):
        if attempt > 0 and time.monotonic() >= deadline:
            break
        try:
            raw = gemini_client.ask(prompt, deadline=deadline)
        except gemini_client.AIQuotaError as e:
            print(f"[{label}] AI 한도 초과: {e}", flush=True)
            return None, api_error(429, "AI_QUOTA_EXCEEDED", "오늘 AI 사용 한도를 다 썼어요. 내일 다시 시도해 주세요.")
        except gemini_client.AIUnavailableError as e:
            print(f"[{label}] AI 응답 없음: {e}", flush=True)
            return None, api_error(503, "AI_UNAVAILABLE", "AI 사용자가 몰려서 응답하지 않아요. 잠시 후 다시 시도해 주세요.")
        try:
            return parser(raw), None
        except AIResponseError as e:
            print(f"[{label}] AI 답변 형식 오류: {e} / 앞부분: {str(raw)[:120]!r}", flush=True)
    return None, api_error(503, "AI_UNAVAILABLE", "AI 답변을 이해하지 못했어요. 다시 시도해 주세요.")


@bp.post("/api/chat")
@api_login_required
def chat():
    setting = g.user.setting
    if setting is None or not g.user.focus_themes:
        return api_error(409, "SETTINGS_REQUIRED", "먼저 예산·목표와 줄이고 싶은 지출을 설정해 주세요.")
    data = request.get_json(silent=True) if request.is_json else None
    message, history, error = validate_chat_input(data)
    if error:
        return api_error(400, "INVALID_INPUT", error)
    prompt = build_chat_prompt(tone=setting.tone, ctx=_user_context(g.user, setting),
                               history=history, message=message)
    result, failure = _ask_ai(prompt, parse_chat_response, "대화")
    if failure is not None:
        return failure
    if result is None:
        return api_error(503, "AI_UNAVAILABLE", "AI 답변을 이해하지 못했어요. 다시 시도해 주세요.")
    saved = _save_chat_records(g.user.id, result["records"])
    return jsonify({"reply": result["reply"], "saved": [consult_to_dict(c) for c in saved]})


CHAT_DEDUP_MINUTES = 10


def _save_chat_records(user_id, records):
    """대화에서 AI가 뽑은 '샀다/참았다'를 가계부(상담 기록)에 바로 저장.
    같은 걸 10분 안에 또 말하면(같은 이름·가격·결과) 두 번 저장하지 않는다."""
    now = datetime.now(timezone.utc)
    saved = []
    for r in records:
        duplicate = Consult.query.filter(
            Consult.user_id == user_id, Consult.reason == CHAT_REASON,
            Consult.item_name == r["item_name"], Consult.price == r["price"],
            Consult.decision == r["decision"],
            Consult.created_at >= now - timedelta(minutes=CHAT_DEDUP_MINUTES),
        ).first()
        if duplicate is not None:
            continue
        consult = Consult(
            user_id=user_id, input_type="TEXT", item_name=r["item_name"], price=r["price"],
            category=r["category"], verdict="BUY" if r["decision"] == "BOUGHT" else "SKIP",
            reason=CHAT_REASON, alternatives=[], decision=r["decision"], decided_at=now,
        )
        db.session.add(consult)
        saved.append(consult)
    if saved:
        db.session.commit()
    return saved


@bp.delete("/api/consults/<int:consult_id>")
@api_login_required
def delete_chat_record(consult_id):
    """대화로 자동 기록된 것만 되돌리기(삭제) 가능. 상담 기록은 샀음/참음만 바꿀 수 있다."""
    consult = db.session.get(Consult, consult_id)
    if consult is None or consult.user_id != g.user.id:
        return api_error(404, "NOT_FOUND", "기록을 찾을 수 없어요.")
    if consult.reason != CHAT_REASON:
        return api_error(400, "INVALID_INPUT", "대화로 기록한 것만 되돌릴 수 있어요.")
    db.session.delete(consult)
    db.session.commit()
    return jsonify({"deleted": consult_id})


@bp.post("/api/analysis")
@api_login_required
def analysis():
    setting = g.user.setting
    if setting is None or not g.user.focus_themes:
        return api_error(409, "SETTINGS_REQUIRED", "먼저 예산·목표와 줄이고 싶은 지출을 설정해 주세요.")
    month = _month_from_args()
    if month is None:
        return api_error(400, "INVALID_INPUT", "month는 YYYY-MM 형식이어야 해요.")
    label, start, end = month
    month_items = _items(g.user.id, start, end, "BOUGHT", 40)
    if not month_items:
        return jsonify({"month": label, "lines": [], "tip": "",
                        "empty": True, "message": "이 달엔 산 기록이 없어서 분석할 게 없어요."})
    month_spent = _spent(g.user.id, start, end)
    q = db.session.query(func.count(Consult.id), func.coalesce(func.sum(_amount()), 0)).filter(
        Consult.user_id == g.user.id, Consult.decision == "SKIPPED")
    skipped_count, skipped_amount = _in_month(q, start, end).one()
    year, mon = label.split("-")
    prompt = build_analysis_prompt(
        tone=setting.tone, ctx=_user_context(g.user, setting), month_label=f"{year}년 {int(mon)}월",
        month_spent=month_spent, month_usage=usage_pct(month_spent, setting.monthly_budget),
        month_stats=_by_category(g.user.id, start, end), month_items=month_items,
        skipped_count=int(skipped_count or 0), skipped_amount=int(skipped_amount or 0))
    result, failure = _ask_ai(prompt, parse_analysis_response, "분석")
    if failure is not None:
        return failure
    if result is None:  # _ask_ai는 결과나 실패 중 하나는 꼭 돌려주지만 만약을 위해
        return api_error(503, "AI_UNAVAILABLE", "AI 답변을 이해하지 못했어요. 다시 시도해 주세요.")
    return jsonify({"month": label, "lines": result["lines"], "tip": result["tip"], "empty": False})
