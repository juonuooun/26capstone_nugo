#!/usr/bin/env python3
"""PWA 대신 직접 응대 요청을 보내 보는 테스트 도구 (Pi에서 실행).

사용법 (~/assistant 폴더에서):
  venv/bin/python pwa_sim.py watch                       # 세션 상태와 대화 줄을 실시간으로 보기
  venv/bin/python pwa_sim.py takeover                    # 직접 응대 시작
  venv/bin/python pwa_sim.py say "잠시만요"                # 빠른 문구 송출
  venv/bin/python pwa_sim.py say "경비실에 맡겨 주세요" --custom   # 직접 입력 문장 송출
  venv/bin/python pwa_sim.py end                         # 직접 응대 종료
  venv/bin/python pwa_sim.py dump sessions/<세션ID>       # 문서를 JSON으로 출력 (PWA 담당자 전달용)
  venv/bin/python pwa_sim.py dump visits/<방문기록ID>
"""
import json
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from firebase_store import init_firebase_app

load_dotenv(Path.home() / ".config" / "assistant" / "clova.env")
db = firestore.client(app=init_firebase_app())


def to_json(value):
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_json(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def current_session():
    snap = db.collection("live").document("current").get()
    return (snap.to_dict() or {}).get("sessionId") if snap.exists else None


def send(kind: str, text: str = "", custom: bool = False) -> None:
    sid = current_session()
    if not sid:
        print("진행 중인 세션이 없습니다. 먼저 초인종 버튼을 눌러 주세요.")
        return
    cid = str(uuid.uuid4())
    data = {"type": kind, "status": "pending", "createdAt": firestore.SERVER_TIMESTAMP}
    if kind == "say":
        data.update(text=text, textSource="custom" if custom else "preset", endAfter=False)
    ref = db.collection("sessions").document(sid).collection("commands").document(cid)
    ref.set(data)
    print(f"요청 보냄: sessions/{sid}/commands/{cid}  {data['type']} {text}")
    started = time.monotonic()
    while time.monotonic() - started < 30:
        result = ref.get().to_dict() or {}
        if result.get("status") not in ("pending", "processing"):
            extra = ""
            if kind == "say":
                extra = f" text={result['text'] if 'text' in result else '(삭제됨)'}"
            print(f"결과({time.monotonic() - started:.1f}초): status={result.get('status')} "
                  f"errorCode={result.get('errorCode')}{extra}")
            return
        time.sleep(0.5)
    print("30초 동안 결과가 없습니다. 누고 프로그램이 실행 중인지 확인하세요.")


def watch() -> None:
    print("live/current와 대화 줄을 1초마다 확인합니다. 종료: Ctrl+C")
    sid, last_seq, last_status = None, 0, None
    while True:
        live = db.collection("live").document("current").get().to_dict() or {}
        if live.get("sessionId") != sid and live.get("sessionId"):
            sid, last_seq = live["sessionId"], 0
            print(f"\n=== 새 세션 {sid} ===")
        if sid:
            sess = db.collection("sessions").document(sid).get().to_dict() or {}
            if sess.get("status") != last_status:
                last_status = sess.get("status")
                print(f"[상태] {last_status}  endReason={sess.get('endReason')}  visitType={sess.get('visitType')}")
            msgs = (db.collection("sessions").document(sid).collection("messages")
                    .where(filter=FieldFilter("seq", ">", last_seq)).order_by("seq").stream())
            for m in msgs:
                d = m.to_dict()
                last_seq = d["seq"]
                print(f"  {d['messageId']} [{d['speaker']:7}] {d['text']}  ({d['source']})")
        time.sleep(1)


def dump(path: str) -> None:
    ref = db.document(path)
    snap = ref.get()
    if not snap.exists:
        print(f"{path} 문서가 없습니다.")
        return
    out = {"path": path, "data": to_json(snap.to_dict())}
    if path.startswith("sessions/"):
        for sub in ("messages", "commands"):
            out[sub] = {d.id: to_json(d.to_dict()) for d in ref.collection(sub).stream()}
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
    elif args[0] == "watch":
        try:
            watch()
        except KeyboardInterrupt:
            pass
    elif args[0] in ("takeover", "end"):
        send(args[0])
    elif args[0] == "say" and len(args) >= 2:
        send("say", args[1], custom="--custom" in args)
    elif args[0] == "dump" and len(args) == 2:
        dump(args[1])
    else:
        print(__doc__)