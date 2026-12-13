#!/usr/bin/env python3
"""방문자 응대용 저장소.

- FirestoreStore: 서비스 계정 키가 있을 때 사용 (settings/current 읽기, visits 쓰기)
- LocalStore: 키가 없을 때 쓰는 테스트용 저장소 (설정은 환경변수, 기록은 파일에 저장)
"""
import json
import os
from datetime import datetime
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "assistant"
DEFAULT_CREDENTIALS = CONFIG_DIR / "serviceAccount.json"
LOCAL_LOG = Path.home() / "assistant" / "visits_local.jsonl"

def init_firebase_app(credentials_path=None):
    """Firebase 앱을 한 번만 초기화합니다. 이미 초기화돼 있으면 그 앱을 그대로 돌려줍니다."""
    import firebase_admin
    from firebase_admin import credentials

    try:
        return firebase_admin.get_app()  # 이미 다른 곳에서 초기화했다면 재사용
    except ValueError:
        pass

    path = Path(credentials_path or os.getenv("FIREBASE_CREDENTIALS") or DEFAULT_CREDENTIALS)
    options = {}
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip()
    if bucket_name:
        options["storageBucket"] = bucket_name  # 사진 업로드(Storage)도 같은 앱으로 쓰기 위함
    return firebase_admin.initialize_app(credentials.Certificate(str(path)), options)

class FirestoreStore:
    def __init__(self, credentials_path: Path) -> None:
        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except ImportError as exc:
            raise RuntimeError(
                "firebase-admin이 설치되어 있지 않습니다. 파이에서 "
                "'venv/bin/pip install firebase-admin'을 실행해 주세요."
            ) from exc
        app = init_firebase_app(credentials_path)
        self._db = firestore.client(app=app)
        self._app = app
        self._server_timestamp = firestore.SERVER_TIMESTAMP

    def get_settings(self) -> dict:
        doc = self._db.collection("settings").document("current").get()
        if not doc.exists:
            raise RuntimeError("Firestore에 settings/current 문서가 없습니다.")
        return doc.to_dict() or {}

    def save_visit(self, visit: dict) -> str:
        data = dict(visit)
        data["createdAt"] = self._server_timestamp
        _, ref = self._db.collection("visits").add(data)
        return ref.id
    
    def upload_photo(self, local_path: Path, object_name: str) -> str:
        """사진을 Firebase Storage에 올리고 gs:// 경로를 돌려줍니다."""
        from firebase_admin import storage
        bucket = storage.bucket(app=self._app)
        bucket.blob(object_name).upload_from_filename(str(local_path), content_type="image/jpeg")
        return f"gs://{bucket.name}/{object_name}"


class LocalStore:
    """Firebase 없이 대화 흐름만 시험하기 위한 저장소."""

    def get_settings(self) -> dict:
        return {
            "homeStatus": os.getenv("MOCK_HOME_STATUS", "home"),
            "recipientName": os.getenv("MOCK_RECIPIENT_NAME", "홍길동"),
        }

    def save_visit(self, visit: dict) -> str:
        data = dict(visit)
        data["createdAt"] = datetime.now().isoformat(timespec="seconds")
        LOCAL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOCAL_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False) + "\n")
        return f"local-{data['createdAt']}"
    
    def upload_photo(self, local_path: Path, object_name: str) -> str:
        return str(local_path)  # 로컬 테스트 모드: 업로드 없이 로컬 경로만 기록


def get_store():
    credentials_path = Path(os.getenv("FIREBASE_CREDENTIALS") or DEFAULT_CREDENTIALS)
    if credentials_path.exists():
        print(f"[Firebase 모드] 서비스 계정 키: {credentials_path}")
        return FirestoreStore(credentials_path)
    print(
        f"[로컬 테스트 모드] {credentials_path} 파일이 없어 Firebase 대신 로컬 저장소를 씁니다.\n"
        "  - 재실 상태: 환경변수 MOCK_HOME_STATUS (home/away, 기본 home)\n"
        "  - 수취인 이름: 환경변수 MOCK_RECIPIENT_NAME (기본 홍길동)\n"
        f"  - 방문기록: {LOCAL_LOG}"
    )
    return LocalStore()
