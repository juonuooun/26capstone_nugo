#!/usr/bin/env python3
"""NUGO 실시간 응대 세션 (Pi ↔ PWA 연동).

Firestore 구조 (연동 명세 문서 1·2번과 같음)
  live/current                          현재 세션 포인터 {sessionId, status, updatedAt}
  sessions/{sessionId}                  세션 상태
  sessions/{sessionId}/messages/{0001}  대화 한 줄 (Pi가 씀)
  sessions/{sessionId}/commands/{uuid}  직접 응대 요청 (PWA가 쓰고 Pi가 결과를 씀)
  push_tokens/{token}                   PWA가 저장한 FCM 토큰

Firebase가 없으면(로컬 테스트 모드) NullSession이 쓰여서 아무것도 올리지 않습니다.
"""
from __future__ import annotations

import random
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional

KST = timezone(timedelta(hours=9))
COMMAND_EXPIRE_SEC = 30        # 만든 지 이보다 오래된 요청은 재생하지 않음
SESSION_KEEP_HOURS = 24        # 종료된 세션 데이터 보관 시간
LATE_COMMAND_WATCH_SEC = 120   # 종료 후에도 이 시간 동안 늦게 온 요청을 ignored로 표시


class TakeoverRequested(Exception):
    """사용자가 '직접 응대'를 눌렀을 때 AI 응대를 빠져나오기 위한 신호."""


def _safe(label: str, fn, *args, **kwargs):
    """Firestore 쓰기 실패가 방문자 응대를 멈추지 않도록 오류만 출력합니다."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        print(f"[세션] {label} 실패: {type(exc).__name__}: {exc}")
        return None


# ───────────────────────── Firebase 없이 쓰는 빈 세션 ─────────────────────────
class NullSession:
    session_id = None

    def update(self, **fields): pass
    def set_visit_type(self, visit_type, category): pass
    def add_message(self, speaker, text, source, command_id=None): pass
    def request_intervention(self, reason, timeout_sec): pass
    def alert_risk(self, reason): pass
    def set_photo(self, path): pass
    def takeover_pending(self) -> bool: return False
    def has_pending(self) -> bool: return False
    def reject_non_takeover(self): pass
    def block_takeover(self): pass
    def start_user_mode(self): pass
    def pop_command(self): return None
    def take_end(self): return None
    def reject_pending_say(self): pass
    def finish_command(self, cid, status, code=None, message=None, delete_text=False): pass
    def end(self, reason, visit_id=None): pass


# ───────────────────────── 실제 세션 ─────────────────────────
class LiveSession:
    def __init__(self, db, app, home_status: str, voice_gender: str) -> None:
        from google.cloud import firestore as gcf

        self._gcf = gcf
        self.db = db
        self.app = app
        rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
        self.session_id = f"s_{datetime.now(KST).strftime('%Y%m%d_%H%M%S')}_{rand}"
        self.ref = db.collection("sessions").document(self.session_id)
        self._live = db.collection("live").document("current")
        self._msgs = self.ref.collection("messages")
        self._cmds = self.ref.collection("commands")

        self._seq = 0
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}   # 처리 전 요청 {commandId: data}
        self._ended = False
        self._takeover_blocked = False
        self._custom_msg_ids: list[str] = []
        self._visit_type: Optional[str] = None
        self._exec = ThreadPoolExecutor(max_workers=1)  # 대화 줄·상태 쓰기를 순서대로 백그라운드 처리

        now = gcf.SERVER_TIMESTAMP
        self.ref.set({
            "sessionId": self.session_id,
            "status": "ai_handling",
            "startedAt": now, "updatedAt": now,
            "endedAt": None, "endReason": None,
            "visitType": None, "category": None,
            "homeStatus": home_status, "voiceGender": voice_gender,
            "interventionRequested": False, "interventionReason": None,
            "interventionRequestedAt": None, "interventionDeadlineAt": None,
            "riskAlert": False, "photoStoragePath": None, "visitId": None,
        })
        self._live.set({"sessionId": self.session_id, "status": "ai_handling", "updatedAt": now})
        self._watch = self._cmds.on_snapshot(self._on_commands)
        print(f"[세션] 시작: {self.session_id}")

    # ── 내부 도우미 ──
    def _submit(self, label, fn, *args, **kwargs):
        try:
            self._exec.submit(_safe, label, fn, *args, **kwargs)
        except RuntimeError:  # 종료 후
            _safe(label, fn, *args, **kwargs)

    def _flush(self):
        if not self._ended:
            try:
                self._exec.submit(lambda: None).result(timeout=10)
            except Exception:
                pass

    # ── 세션 문서 ──
    def update(self, **fields):
        fields["updatedAt"] = self._gcf.SERVER_TIMESTAMP
        self._submit("세션 갱신", self.ref.update, fields)
        if "status" in fields:
            self._submit("live/current 갱신", self._live.set, {
                "sessionId": self.session_id, "status": fields["status"],
                "updatedAt": self._gcf.SERVER_TIMESTAMP,
            })

    def set_visit_type(self, visit_type, category):
        self._visit_type = visit_type
        self.update(visitType=visit_type, category=category)

    def set_photo(self, path):
        self.update(photoStoragePath=path)

    def add_message(self, speaker, text, source, command_id=None):
        with self._lock:  # 받아쓰기(백그라운드)와 문구 재생이 동시에 줄을 추가할 수 있음
            self._seq += 1
            mid = f"{self._seq:04d}"
        if source == "user_custom":
            self._custom_msg_ids.append(mid)
        self._submit("대화 줄 저장", self._msgs.document(mid).set, {
            "messageId": mid, "seq": self._seq, "speaker": speaker, "text": text,
            "source": source, "commandId": command_id,
            "createdAt": self._gcf.SERVER_TIMESTAMP,
        })

    def request_intervention(self, reason, timeout_sec):
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(seconds=timeout_sec)
        self.update(status="awaiting_user", interventionRequested=True, interventionReason=reason,
                    interventionRequestedAt=now, interventionDeadlineAt=deadline)
        self._submit("푸시", send_push, self.db, self.app,
                     "방문자 응대 요청", f"{reason} · {timeout_sec}초 안에 직접 응대를 눌러 주세요",
                     {"kind": "intervention_request", "sessionId": self.session_id,
                      "visitType": self._visit_type or "", "reason": reason,
                      "deadlineAt": deadline.isoformat()})

    def alert_risk(self, reason):
        self.update(riskAlert=True)
        self._submit("푸시", send_push, self.db, self.app,
                     "위험·미확인 방문", f"{reason} · 라이브 화면에서 확인해 주세요",
                     {"kind": "risk_alert", "sessionId": self.session_id,
                      "visitType": self._visit_type or "", "reason": reason})

    # ── PWA 요청(commands) ──
    def _on_commands(self, docs, changes, read_time):
        """Firestore가 백그라운드 스레드에서 부르는 함수: 새 요청을 _pending에 모읍니다."""
        for change in changes:
            doc = change.document
            data = doc.to_dict() or {}
            if change.type.name == "REMOVED" or data.get("status") != "pending":
                with self._lock:
                    self._pending.pop(doc.id, None)
                continue
            if self._ended:
                self._reject(doc.id, "ignored", "session_ended", "세션이 이미 종료됨")
                continue
            with self._lock:
                self._pending[doc.id] = data

    def _claim(self, cid) -> Optional[dict]:
        """pending → processing (트랜잭션). 이미 다른 곳에서 처리했으면 None."""
        ref = self._cmds.document(cid)
        gcf = self._gcf

        @gcf.transactional
        def run(transaction):
            snap = ref.get(transaction=transaction)
            if not snap.exists or (snap.to_dict() or {}).get("status") != "pending":
                return None
            transaction.update(ref, {"status": "processing"})
            return snap.to_dict()

        with self._lock:
            self._pending.pop(cid, None)
        return _safe("요청 확인", run, self.db.transaction())

    def finish_command(self, cid, status, code=None, message=None, delete_text=False):
        self._flush()  # 대화 줄이 먼저 올라간 뒤 done이 보이도록
        data = {"status": status, "processedAt": self._gcf.SERVER_TIMESTAMP,
                "errorCode": code, "error": message}
        if delete_text:
            data["text"] = self._gcf.DELETE_FIELD
        _safe("요청 결과 저장", self._cmds.document(cid).update, data)
        print(f"[요청] {cid[:8]} → {status}{f' ({code})' if code else ''}")

    def _reject(self, cid, status, code, message):
        data = self._claim(cid)
        if data is not None:
            self.finish_command(cid, status, code, message,
                                delete_text=data.get("textSource") == "custom")

    def _sorted_pending(self):
        with self._lock:
            items = list(self._pending.items())
        far = datetime.max.replace(tzinfo=timezone.utc)
        return sorted(items, key=lambda kv: kv[1].get("createdAt") or far)

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def takeover_pending(self) -> bool:
        if self._takeover_blocked:
            return False
        with self._lock:
            return any(d.get("type") == "takeover" for d in self._pending.values())

    def reject_non_takeover(self):
        """AI 응대 중에 온 say/end 요청은 재생하지 않습니다(not_user_mode)."""
        for cid, data in self._sorted_pending():
            if data.get("type") != "takeover":
                self._reject(cid, "ignored", "not_user_mode", "직접 응대를 시작하기 전의 요청")

    def block_takeover(self):
        """개입 대기 시간이 지나면 이후 takeover는 받지 않습니다(종료 시 ignored)."""
        self._takeover_blocked = True

    def start_user_mode(self):
        self.update(status="user_handling")
        for cid, data in self._sorted_pending():
            if data.get("type") == "takeover" and self._claim(cid) is not None:
                self.finish_command(cid, "done")
    def take_end(self):
        """대기 중 종료(end) 요청이 있으면 처리 중으로 바꾸고 commandId를 돌려줍니다."""
        with self._lock:
            cid = next((c for c, d in self._pending.items() if d.get("type") == "end"), None)
        if cid is None or self._claim(cid) is None:
            return None
        print(f"[요청] end 수신 ({cid[:8]}) → 대기 문구 취소 후 종료", flush=True)
        return cid

    def reject_pending_say(self):
        """종료 요청이 왔으므로 아직 재생하지 않은 문구는 재생하지 않습니다."""
        for cid, data in self._sorted_pending():
            if data.get("type") == "say":
                self._reject(cid, "ignored", "session_ended", "종료 요청으로 취소됨")
    def pop_command(self):
        """처리할 다음 요청을 (commandId, data)로 돌려줍니다. 없으면 None."""
        now = datetime.now(timezone.utc)
        for cid, _ in self._sorted_pending():
            data = self._claim(cid)
            if data is None:
                continue
            created = data.get("createdAt")
            if created is not None and (now - created).total_seconds() > COMMAND_EXPIRE_SEC:
                self.finish_command(cid, "ignored", "expired", "너무 늦게 도착한 요청",
                                    delete_text=data.get("textSource") == "custom")
                continue
            return cid, data
        return None

    # ── 종료 ──
    def end(self, reason, visit_id=None):
        for cid, _ in self._sorted_pending():
            self._reject(cid, "ignored", "session_ended", "세션이 종료됨")
        self.update(status="ended", endedAt=self._gcf.SERVER_TIMESTAMP,
                    endReason=reason, visitId=visit_id)
        for mid in self._custom_msg_ids:  # 직접 입력 문장은 세션이 끝나면 지움
            self._submit("직접 입력 문장 삭제", self._msgs.document(mid).update, {"text": None})
        self._ended = True
        self._exec.shutdown(wait=True)
        time.sleep(1)
        _safe("live/current 초기화", self._live.set,
              {"sessionId": None, "status": "idle", "updatedAt": self._gcf.SERVER_TIMESTAMP})
        threading.Timer(LATE_COMMAND_WATCH_SEC, lambda: _safe("구독 해제", self._watch.unsubscribe)).start()
        threading.Thread(target=cleanup_old_sessions, args=(self.db,), daemon=True).start()
        print(f"[세션] 종료: {self.session_id} ({reason})")


# ───────────────────────── 세션 열기·정리·일정·푸시 ─────────────────────────
def _where(col, field, op, value):
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return col.where(filter=FieldFilter(field, op, value))
    except ImportError:
        return col.where(field, op, value)


def find_current_schedule(store) -> Optional[dict]:
    """visit_schedules에서 startAt ≤ 지금 ≤ endAt인 일정 하나(가장 최근 시작)를 돌려줍니다."""
    db = getattr(store, "_db", None)
    if db is None:
        return None
    from google.cloud import firestore as gcf
    now = datetime.now(timezone.utc)
    try:
        query = (_where(db.collection("visit_schedules"), "startAt", "<=", now)
                 .order_by("startAt", direction=gcf.Query.DESCENDING).limit(20))
        for snap in query.stream():
            data = snap.to_dict() or {}
            end_at = data.get("endAt")
            if end_at is not None and end_at >= now:
                return {"id": snap.id, "title": data.get("title"), "type": data.get("type"),
                        "startAt": data.get("startAt"), "endAt": end_at}
    except Exception as exc:
        print(f"[일정] 조회 실패: {exc}")
    return None


def find_today_schedules(store) -> list:
    """오늘(한국 시간) 날짜에 걸친 visit_schedules 일정 목록. 시작 시각이 지금과 가까운 순.
    시간은 달라질 수 있으므로 날짜만 맞으면 후보로 봅니다."""
    db = getattr(store, "_db", None)
    if db is None:
        return []
    from google.cloud import firestore as gcf
    now = datetime.now(KST)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    found = []
    try:
        query = (_where(db.collection("visit_schedules"), "startAt", "<", day_end)
                 .order_by("startAt", direction=gcf.Query.DESCENDING).limit(50))
        for snap in query.stream():
            data = snap.to_dict() or {}
            start = data.get("startAt")
            end = data.get("endAt") or start
            if start is None or end < day_start:
                continue
            found.append({"id": snap.id, "title": data.get("title"), "type": data.get("type"),
                          "startAt": start, "endAt": end})
    except Exception as exc:
        print(f"[일정] 조회 실패: {exc}")
    found.sort(key=lambda s: abs((s["startAt"] - now).total_seconds()))
    return found


def open_session(store, home_status: str, voice_gender: str):
    """Firebase 모드면 LiveSession, 아니면(또는 실패하면) NullSession."""
    db, app = getattr(store, "_db", None), getattr(store, "_app", None)
    if db is None:
        return NullSession()
    session = _safe("세션 생성", LiveSession, db, app, home_status, voice_gender)
    return session or NullSession()


def init_live(store) -> None:
    """프로그램 시작 시 live/current를 idle로 맞추고 오래된 세션을 정리합니다."""
    db = getattr(store, "_db", None)
    if db is None:
        return
    from google.cloud import firestore as gcf
    _safe("live/current 초기화", db.collection("live").document("current").set,
          {"sessionId": None, "status": "idle", "updatedAt": gcf.SERVER_TIMESTAMP})
    threading.Thread(target=cleanup_old_sessions, args=(db,), daemon=True).start()


def cleanup_old_sessions(db) -> None:
    """종료 후 SESSION_KEEP_HOURS가 지난 세션(대화 줄·요청 포함)을 삭제합니다."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=SESSION_KEEP_HOURS)
    col = db.collection("sessions")
    try:
        query = _where(col, "endedAt", "<", cutoff)
        count = 0
        for snap in query.stream():
            for sub in ("messages", "commands"):
                for doc in snap.reference.collection(sub).stream():
                    doc.reference.delete()
            snap.reference.delete()
            count += 1
        if count:
            print(f"[세션] 오래된 세션 {count}개 삭제")
    except Exception as exc:
        print(f"[세션] 오래된 세션 정리 실패: {exc}")


def send_push(db, app, title: str, body: str, data: dict) -> None:
    """push_tokens에 저장된 모든 기기로 FCM 알림을 보냅니다."""
    from firebase_admin import messaging

    snaps = list(db.collection("push_tokens").stream())
    tokens = [(s.to_dict() or {}).get("token") or s.id for s in snaps]
    if not tokens:
        print("[푸시] 등록된 기기(push_tokens)가 없어 건너뜁니다.")
        return
    message = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=title, body=body),
        data={k: str(v) for k, v in data.items()},
    )
    response = messaging.send_each_for_multicast(message, app=app)
    print(f"[푸시] {response.success_count}/{len(tokens)}개 기기 전송: {title}")
    for snap, result in zip(snaps, response.responses):
        if not result.success:
            print(f"[푸시] 실패: {result.exception}")
            if isinstance(result.exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                _safe("무효 토큰 삭제", snap.reference.delete)