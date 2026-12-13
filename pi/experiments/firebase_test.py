
import os
from pathlib import Path
from datetime import datetime, timezone

import firebase_admin
from firebase_admin import credentials, db

CONFIG_DIR = Path.home() / ".config" / "assistant"
SERVICE_ACCOUNT = CONFIG_DIR / "firebase-service-account.json"

# Firebase Console의 Realtime Database URL로 바꿔 주세요.
DATABASE_URL = "https://<프로젝트ID>-default-rtdb.asia-southeast1.firebasedatabase.app/"

def main():
    if not SERVICE_ACCOUNT.exists():
        raise FileNotFoundError(
            f"Firebase 서비스 계정 파일이 없습니다: {SERVICE_ACCOUNT}"
        )

    cred = credentials.Certificate(str(SERVICE_ACCOUNT))
    firebase_admin.initialize_app(
        cred,
        {"databaseURL": DATABASE_URL},
    )

    # 현재 설정 저장
    db.reference("settings/current").update({
        "homeStatus": "home",
        "recipientName": "이주아",
    })

    # 테스트 방문 기록 저장
    visit = {
        "type": "test",
        "purposeText": "Firebase 연결 테스트",
        "recipientMatched": False,
        "requiresAction": False,
        "summary": "테스트 기록",
        "createdAt": int(datetime.now(timezone.utc).timestamp() * 1000),
    }

    result = db.reference("visits").push(visit)
    print("Firebase 저장 성공!")
    print("방문 기록 ID:", result.key)

if __name__ == "__main__":
    main()
