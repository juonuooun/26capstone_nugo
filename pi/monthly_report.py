#!/usr/bin/env python3
"""NUGO 월간 리포트 집계 → Firestore monthly_reports/{YYYY-MM}.

사용법 (~/assistant 폴더에서):
  venv/bin/python monthly_report.py             # 이번 달(한국 시간) 집계 후 저장
  venv/bin/python monthly_report.py 2026-11     # 지정한 달
  venv/bin/python monthly_report.py --print     # 저장하지 않고 결과만 출력

자동 실행: install_services.sh가 1시간마다 이번 달 리포트를 다시 계산하도록 등록합니다.

데이터 출처
  visits            방문 기록 (createdAt 기준으로 그 달의 방문을 모음)
  delivery_events   현관 움직임 기록 (startedAtTs 기준. 이 필드가 생기기 전 기록은 제외)
"""
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from firebase_admin import firestore

from firebase_store import init_firebase_app

KST = timezone(timedelta(hours=9))
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]
SAVED_MINUTES_PER_AI_VISIT = 2   # 절약 시간 추정: AI 단독 처리 1건당 아낀 시간(분). 기획 확정 필요
LONG_STAY_SEC = 120              # 이 시간 이상 머문 움직임 = 오래 머문 방문(배회 의심)
LEGACY_TYPES = {"other": "general"}  # v1 기록의 type 값을 v2 기준으로 맞춤


def month_range(month: str):
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=KST)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


def where(col, field, op, value):
    from google.cloud.firestore_v1.base_query import FieldFilter
    return col.where(filter=FieldFilter(field, op, value))


def build_report(db, month: str) -> dict:
    start, end = month_range(month)

    # ── 방문 기록 ──
    visits = [d.to_dict() for d in
              where(where(db.collection("visits"), "createdAt", ">=", start), "createdAt", "<", end).stream()]
    types = Counter()
    by_weekday, by_block, by_day = Counter(), Counter(), Counter()
    away_total = away_ai = 0
    response_sec = 0.0
    handled = Counter()
    for v in visits:
        visit_type = LEGACY_TYPES.get(v.get("type"), v.get("type") or "unclear")
        types[visit_type] += 1
        when = (v.get("visitStartedAt") or v.get("createdAt")).astimezone(KST)
        by_weekday[WEEKDAYS[when.weekday()]] += 1
        block = when.hour // 2 * 2
        by_block[f"{block:02d}-{block + 2:02d}"] += 1
        by_day[when.strftime("%Y-%m-%d")] += 1
        if v.get("homeStatus") == "away":
            away_total += 1
            if v.get("handledBy") == "ai":
                away_ai += 1
        response_sec += float(v.get("durationSec") or 0)
        if v.get("handledBy"):
            handled[v["handledBy"]] += 1

    def top(counter: Counter):
        if not counter:
            return None, 0
        key, count = counter.most_common(1)[0]
        return key, count

    weekday, weekday_count = top(by_weekday)
    block, block_count = top(by_block)
    day, day_count = top(by_day)
    handled_total = handled["ai"] + handled["user"]

    # ── 현관 움직임 기록 ──
    events = [d.to_dict() for d in
              where(where(db.collection("delivery_events"), "startedAtTs", ">=", start),
                    "startedAtTs", "<", end).stream()]
    stays = [float(e.get("stay_seconds") or 0) for e in events]

    return {
        "month": month,
        "timezone": "Asia/Seoul",
        "generatedAt": firestore.SERVER_TIMESTAMP,
        # A. 방문 횟수·유형
        "totalVisits": len(visits),
        "visitsByType": dict(types),                 # parcel, registered_mail, food_delivery, inspection, general, risk_unknown, unclear
        "riskUnknownVisits": types.get("risk_unknown", 0),
        "motionWithoutDoorbell": sum(1 for e in events if not e.get("doorbell_during_event")),
        # B. 시간 패턴
        "busiestWeekday": weekday, "busiestWeekdayCount": weekday_count,
        "busiestTimeBlock": block, "busiestTimeBlockCount": block_count,   # "14-16" = 오후 2~4시
        "busiestDay": day, "busiestDayCount": day_count,
        "visitsByWeekday": dict(by_weekday),
        "visitsByTimeBlock": dict(by_block),
        "visitsWhileAway": away_total,
        # C. 누고 응대 성과
        "totalResponseMinutes": round(response_sec / 60, 1),
        "aiOnlyVisits": handled["ai"],
        "userHandledVisits": handled["user"],
        "aiOnlyRatio": round(handled["ai"] / handled_total, 3) if handled_total else None,
        "savedMinutesEstimate": handled["ai"] * SAVED_MINUTES_PER_AI_VISIT,
        "savedMinutesPerAiVisit": SAVED_MINUTES_PER_AI_VISIT,
        "aiHandledWhileAway": away_ai,
        # D. 현관 상황
        "newObjectCandidates": sum(1 for e in events if e.get("new_object_candidate")),
        "avgStaySeconds": round(sum(stays) / len(stays), 1) if stays else None,
        "longStayEvents": sum(1 for s in stays if s >= LONG_STAY_SEC),
        "longStayThresholdSec": LONG_STAY_SEC,
    }


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    month = args[0] if args else datetime.now(KST).strftime("%Y-%m")
    load_dotenv(Path.home() / ".config" / "assistant" / "clova.env")
    db = firestore.client(app=init_firebase_app())
    report = build_report(db, month)
    if "--print" in sys.argv:
        shown = {k: v for k, v in report.items() if k != "generatedAt"}
        print(json.dumps(shown, ensure_ascii=False, indent=2))
        return
    db.collection("monthly_reports").document(month).set(report)
    print(f"[리포트] monthly_reports/{month} 저장: 방문 {report['totalVisits']}건, "
          f"움직임(초인종 없음) {report['motionWithoutDoorbell']}건")


if __name__ == "__main__":
    main()