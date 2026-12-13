#!/usr/bin/env python3
"""NUGO 카메라 감시: 실시간 영상 전송 + 모션 이벤트 사진 저장 + 장면의 지속적 변화 비교.

- 카메라는 이 프로그램 하나만 엽니다. H264 영상은 MediaMTX(/cam_video)로 보내고,
  같은 프레임을 축소해서 움직임·새 물체를 분석합니다.
- 고정된 카메라에서 기준 장면과 모션 종료 후 장면을 비교해 변화가 크면 1차 후보로 보고,
  Gemini에 전/후 사진 2장을 보내 '새로 놓인 물건'인지 한 번 더 확인합니다(2단계 판정).
- 1초마다 최신 장면을 /dev/shm/nugo_latest.jpg에 저장합니다(초인종 프로그램이 방문 사진으로 사용).
- 결과: ~/assistant/visitor_photos/ 사진, ~/assistant/delivery_events.jsonl 기록,
  Firebase 설정이 있으면 사진 3장은 Cloud Storage, 이벤트 메타데이터는 Firestore delivery_events에 저장.

실행 환경: Picamera2, OpenCV, NumPy, python-dotenv, firebase-admin.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
from dotenv import load_dotenv
from firebase_admin import firestore, storage
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import FfmpegOutput

from firebase_store import init_firebase_app

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:  # google-genai가 없으면 사진 비교만으로 판정
    genai = None

ASSISTANT_DIR = Path.home() / "assistant"
PHOTO_DIR = ASSISTANT_DIR / "visitor_photos"
EVENT_LOG = ASSISTANT_DIR / "delivery_events.jsonl"
ENV_FILE = Path.home() / ".config" / "assistant" / "clova.env"
SERVICE_ACCOUNT_FILE = Path.home() / ".config" / "assistant" / "serviceAccount.json"

FRAME_SIZE = (1280, 720)      # 카메라 해상도 (실시간 영상 + 저장 사진)
ANALYSIS_SIZE = (640, 360)    # 움직임 분석은 축소해서 수행 (Pi 3 부담 줄이기)
STREAM_URL = "rtsp://127.0.0.1:8554/cam_video"  # 같은 Pi 안의 MediaMTX (소리는 MediaMTX가 /cam에서 합침)
STREAM_FPS = 15
POLL_INTERVAL_SEC = 0.25
MOTION_PIXEL_THRESHOLD = 20
MIN_MOTION_AREA = 1400
QUIET_SECONDS = 10.0
LATEST_FRAME = Path("/dev/shm/nugo_latest.jpg")   # 초인종 프로그램이 가져갈 최신 장면
VISIT_FLAG = Path("/dev/shm/nugo_visit_active")   # 초인종 대화 중 표시 파일
LATEST_INTERVAL_SEC = 1.0                         # 최신 장면 저장 주기(초)
VISIT_FLAG_MAX_SEC = 180                          # 표시 파일이 이보다 오래되면 무시(비정상 종료 대비)
FRAME_STALL_SEC = 10.0                            # 이 시간 동안 프레임이 없으면 종료 → 자동 실행 서비스가 재시작

# 기준 장면과 이벤트 종료 장면 비교 설정 (320x240 축소 이미지 기준)
# (민감도 하향: 28 / 1.0% / 500 → 35 / 2.0% / 1200)
DIFF_PIXEL_THRESHOLD = 35          # 픽셀 밝기 차이가 이 값 이상이어야 '바뀐 픽셀'
MIN_CHANGED_RATIO = 0.020          # 화면의 2% 이상이 바뀌어야 함
MIN_CHANGED_COMPONENT_AREA = 1200  # 한 덩어리가 이 넓이(약 35x35 픽셀) 이상이어야 함
BASELINE_REFRESH_SEC = 30.0   # 움직임 없이 이만큼 지나면 기준 장면을 현재 장면으로 갱신(햇빛·조명 변화 반영)


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def save_photo(frame: np.ndarray, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(path), frame):
        raise OSError(f"사진 저장에 실패했습니다: {path}")


def grayscale(frame: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def analysis_gray(frame: np.ndarray) -> np.ndarray:
    """움직임 분석용: 축소 후 흑백 변환."""
    small = cv2.resize(frame, ANALYSIS_SIZE, interpolation=cv2.INTER_AREA)
    return grayscale(small)


def has_motion(previous_gray: np.ndarray, current_gray: np.ndarray) -> bool:
    """직전 프레임과의 차이로 움직임 여부를 판정합니다."""
    previous_blur = cv2.GaussianBlur(previous_gray, (5, 5), 0)
    current_blur = cv2.GaussianBlur(current_gray, (5, 5), 0)
    delta = cv2.absdiff(previous_blur, current_blur)
    _, mask = cv2.threshold(delta, MOTION_PIXEL_THRESHOLD, 255, cv2.THRESH_BINARY)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return any(cv2.contourArea(contour) >= MIN_MOTION_AREA for contour in contours)


def compare_scenes(before: np.ndarray, after: np.ndarray) -> dict[str, float | int | bool]:
    """밝기 변화의 영향을 조금 줄인 뒤 기준/종료 장면의 차이를 계산합니다."""
    before_small = cv2.resize(before, (320, 240), interpolation=cv2.INTER_AREA)
    after_small = cv2.resize(after, (320, 240), interpolation=cv2.INTER_AREA)
    before_gray = cv2.GaussianBlur(grayscale(before_small), (5, 5), 0)
    after_gray = cv2.GaussianBlur(grayscale(after_small), (5, 5), 0)

    # 전체 화면이 조금 밝아지거나 어두워진 경우, 중앙값 기준으로 밝기 차이를 보정합니다.
    offset = int(np.median(before_gray.astype(np.int16) - after_gray.astype(np.int16)))
    after_adjusted = np.clip(after_gray.astype(np.int16) + offset, 0, 255).astype(np.uint8)
    delta = cv2.absdiff(before_gray, after_adjusted)
    _, mask = cv2.threshold(delta, DIFF_PIXEL_THRESHOLD, 255, cv2.THRESH_BINARY)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))

    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    component_areas = [int(stats[i, cv2.CC_STAT_AREA]) for i in range(1, count)]
    significant_areas = [area for area in component_areas if area >= 80]
    changed_pixels = sum(significant_areas)
    changed_ratio = changed_pixels / float(mask.shape[0] * mask.shape[1])
    largest_area = max(significant_areas, default=0)
    candidate = (
        changed_ratio >= MIN_CHANGED_RATIO
        and largest_area >= MIN_CHANGED_COMPONENT_AREA
    )

    return {
        "changed_ratio": round(changed_ratio, 5),
        "largest_changed_region": int(largest_area),
        "pixel_candidate": bool(candidate),
    }


def write_latest_frame(frame: np.ndarray) -> None:
    """최신 장면을 임시 파일에 쓴 뒤 한 번에 교체합니다(읽는 쪽이 반쯤 쓴 파일을 읽지 않도록)."""
    tmp = LATEST_FRAME.with_name("nugo_latest.tmp.jpg")
    if cv2.imwrite(str(tmp), frame, [cv2.IMWRITE_JPEG_QUALITY, 85]):
        os.replace(tmp, LATEST_FRAME)


def visit_active() -> bool:
    """초인종 대화 중이면 True."""
    try:
        return time.time() - VISIT_FLAG.stat().st_mtime < VISIT_FLAG_MAX_SEC
    except FileNotFoundError:
        return False


class FrameWatchdog:
    """카메라 신호가 끊겨 capture_array()가 멈추면 프로그램을 종료합니다(systemd가 다시 시작)."""

    def __init__(self, stall_sec: float) -> None:
        self.stall_sec = stall_sec
        self.capture_started: float | None = None  # 프레임을 기다리기 시작한 시각 (업로드 등 다른 작업 시간은 세지 않음)
        threading.Thread(target=self._watch, daemon=True).start()

    def capture(self, camera) -> np.ndarray:
        self.capture_started = time.monotonic()
        frame = camera.capture_array()
        self.capture_started = None
        return frame

    def _watch(self) -> None:
        while True:
            time.sleep(1)
            started = self.capture_started
            stalled = time.monotonic() - started if started is not None else 0.0
            if stalled > self.stall_sec:
                print(f"[카메라] {stalled:.0f}초 동안 프레임이 없습니다. 케이블 연결을 확인하세요. 프로그램을 재시작합니다.",
                      flush=True)
                os._exit(1)


GEMINI_VISION_TIMEOUT_MS = 20000
PACKAGE_CHECK_PROMPT = """두 사진은 고정된 현관 카메라 화면이다. 첫 번째는 사람이 오기 전, 두 번째는 사람이 떠난 뒤다.
두 번째 사진에 새로 놓인 물건(택배 상자, 봉투, 우편물, 음식 봉지, 쇼핑백 등)이 있는지 판단해 JSON만 출력해.
형식: {"new_item": true 또는 false, "item": "물건 종류(없으면 빈 문자열)", "reason": "한 줄 이유"}
빛·그림자·화면 밝기 변화, 문이 조금 열리고 닫힌 것, 원래 있던 물건이 조금 움직인 것은 new_item=false."""


def init_gemini():
    """사진 확인용 Gemini. 키나 라이브러리가 없으면 None → 사진 비교 결과만 사용."""
    load_dotenv(ENV_FILE)
    key = os.getenv("GEMINI_API_KEY")
    if genai is None or not key:
        print("[물체 확인] Gemini를 쓸 수 없어 사진 비교만으로 판정합니다.")
        return None
    models = [os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite"]
    models += [m.strip() for m in (os.getenv("GEMINI_FALLBACK_MODELS") or "gemini-3.1-flash-lite").split(",") if m.strip()]
    client = genai.Client(api_key=key, http_options=genai_types.HttpOptions(timeout=GEMINI_VISION_TIMEOUT_MS))
    return client, list(dict.fromkeys(models))


def ai_check_new_item(gemini, before_path: Path, after_path: Path) -> dict | None:
    """전/후 사진을 Gemini에 보내 새로 놓인 물건이 있는지 확인. 실패하면 None."""
    client, models = gemini
    parts = [
        genai_types.Part.from_bytes(data=before_path.read_bytes(), mime_type="image/jpeg"),
        genai_types.Part.from_bytes(data=after_path.read_bytes(), mime_type="image/jpeg"),
        PACKAGE_CHECK_PROMPT,
    ]
    for model in models:
        try:
            started = time.monotonic()
            resp = client.models.generate_content(
                model=model, contents=parts,
                config=genai_types.GenerateContentConfig(response_mime_type="application/json"))
            data = json.loads(resp.text)
            print(f"[물체 확인] {model} {time.monotonic() - started:.1f}초: {data}")
            return {"new_item": bool(data.get("new_item")), "item": str(data.get("item") or ""),
                    "reason": str(data.get("reason") or "")[:200], "model": model}
        except Exception as exc:
            print(f"[물체 확인] {model} 실패: {str(exc)[:150]}")
    return None


def finish_event(firebase, gemini, record: dict, photo_paths: list[Path], extra: dict) -> None:
    """(뒤에서 실행) 1차 후보면 AI로 확인 → 최종 판정 → JSONL·Firebase 저장.
    카메라 루프를 멈추지 않도록 별도 스레드에서 처리합니다."""
    pixel = record["pixel_candidate"]
    check = ai_check_new_item(gemini, photo_paths[0], photo_paths[2]) if (pixel and gemini) else None
    record["ai_checked"] = check is not None
    if check is not None:
        record.update(ai_new_item=check["new_item"], ai_item=check["item"],
                      ai_reason=check["reason"], ai_model=check["model"])
        final = check["new_item"]
    else:
        final = pixel  # AI 확인을 못 했으면 사진 비교 결과 그대로
    record["new_object_candidate"] = bool(final)
    record["status"] = "possible_new_object" if final else "no_persistent_scene_change"
    if final:
        print(f"[새 물체] {record.get('ai_item') or '변화 감지'} – {record['event_id']}")
    elif pixel:
        print(f"[새 물체 아님] 사진 차이는 있었지만 AI가 새 물건이 아니라고 판단 – {record.get('ai_reason', '')}")
    else:
        print("[변화 없음] 모션 후 기준 장면에 남은 큰 변화가 없습니다.")
    append_event(record)
    upload_event_to_firebase(firebase, record, photo_paths, extra=extra)


def append_event(record: dict) -> None:
    EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record, ensure_ascii=False) + "\n")


def init_firebase():
    """Firebase Storage 버킷과 Firestore를 초기화합니다. 설정이 없으면 None을 반환합니다."""
    load_dotenv(ENV_FILE)
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip()
    if not bucket_name:
        print(f"[Firebase 건너뜀] {ENV_FILE}에 FIREBASE_STORAGE_BUCKET 설정이 없습니다.")
        return None
    if not SERVICE_ACCOUNT_FILE.exists():
        print(f"[Firebase 건너뜀] 서비스 계정 파일이 없습니다: {SERVICE_ACCOUNT_FILE}")
        return None

    try:
        app = init_firebase_app(SERVICE_ACCOUNT_FILE)  # firebase_store.py의 공통 초기화
        return firestore.client(app=app), storage.bucket(bucket_name, app=app)
    except Exception as exc:
        print(f"[Firebase 초기화 실패] {exc}")
        return None


def upload_event_to_firebase(firebase, record: dict, photo_paths: list[Path], extra: dict | None = None) -> None:
    """이벤트 사진 3장을 Storage에 올리고 메타데이터를 Firestore에 기록합니다.
    extra: Firestore에만 넣을 값(Timestamp 등 JSONL에 쓸 수 없는 값)."""
    if firebase is None:
        return
    db, bucket = firebase
    event_id = record["event_id"]
    uploaded_paths: dict[str, str] = {}
    try:
        for photo_path in photo_paths:
            object_name = f"delivery_events/{event_id}/{photo_path.name}"
            blob = bucket.blob(object_name)
            blob.upload_from_filename(str(photo_path), content_type="image/jpeg")
            uploaded_paths[photo_path.name] = f"gs://{bucket.name}/{object_name}"
            print(f"[Storage 업로드 완료] {photo_path.name}")

        cloud_record = dict(record)
        cloud_record.update(extra or {})
        cloud_record["storage_paths"] = uploaded_paths
        cloud_record["uploaded_to_storage"] = True
        cloud_record["upload_completed_at"] = datetime.now().isoformat(timespec="seconds")
        db.collection("delivery_events").document(event_id).set(cloud_record)
        print(f"[Firestore 저장 완료] delivery_events/{event_id}")
    except Exception as exc:
        print(f"[Firebase 업로드 실패] {exc}")
        print("[안내] 로컬 사진과 JSONL 이벤트 기록은 유지되어 있습니다.")


def main() -> None:
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    print("[NUGO 카메라 감시] 카메라를 준비합니다.")
    print("[안내] 실시간 영상 전송, 사진 저장, 장면 변화 후보 감지, Firebase 업로드를 수행합니다.")
    print("[안내] 종료하려면 Ctrl+C를 누르세요.")
    firebase = init_firebase()
    gemini = init_gemini()

    camera = Picamera2()
    config = camera.create_video_configuration(
        main={"size": FRAME_SIZE, "format": "RGB888"},  # Picamera2의 RGB888 = OpenCV용 BGR 순서
        controls={"FrameRate": STREAM_FPS},
    )
    camera.configure(config)
    encoder = H264Encoder(bitrate=1_500_000, repeat=True, iperiod=15)
    stream_output = FfmpegOutput(f"-f rtsp -rtsp_transport tcp {STREAM_URL}")
    camera.start_recording(encoder, stream_output)
    print(f"[실시간 영상] MediaMTX로 전송 중: {STREAM_URL}")

    watchdog = FrameWatchdog(FRAME_STALL_SEC)
    try:
        time.sleep(2.0)
        baseline = watchdog.capture(camera)
        previous_gray = analysis_gray(baseline)
        save_photo(baseline, ASSISTANT_DIR / "delivery_reference_startup.jpg")
        print("[준비 완료] 현재 장면을 비교 기준으로 저장했습니다.")
        print(f"[사진 폴더] {PHOTO_DIR}")

        event_active = False
        event_started_at = ""
        event_started_utc: datetime | None = None
        doorbell_seen = False            # 이벤트 중 초인종 대화가 있었는지 (리포트: 초인종 없는 움직임 구분)
        last_motion_at = 0.0
        event_id = ""
        before_frame: np.ndarray | None = None
        motion_photo_path: Path | None = None
        before_photo_path: Path | None = None
        last_latest_at = 0.0
        last_seen_motion = time.monotonic()
        last_baseline_at = time.monotonic()

        while True:
            frame = watchdog.capture(camera)
            # MediaMTX 재시작 등으로 영상 전송(ffmpeg)이 끊기면 종료 → 자동 실행 서비스가 다시 연결
            sender = getattr(stream_output, "ffmpeg", None)
            if sender is not None and sender.poll() is not None:
                print("[실시간 영상] MediaMTX 전송이 끊겼습니다. 다시 연결하기 위해 재시작합니다.", flush=True)
                os._exit(1)
            current_gray = analysis_gray(frame)
            moving = has_motion(previous_gray, current_gray)
            now = time.monotonic()
            in_visit = visit_active()

            # 초인종 프로그램이 가져갈 최신 장면을 1초마다 저장
            if now - last_latest_at >= LATEST_INTERVAL_SEC:
                write_latest_frame(frame)
                last_latest_at = now

            if not event_active and moving:
                event_active = True
                event_started_utc = datetime.now(timezone.utc)   # Firestore Timestamp(startedAtTs)
                # 같은 순간을 Pi 시간대(+09:00 포함) 문자열로 기록 → 두 필드가 항상 같은 시각을 가리킴
                event_started_at = event_started_utc.astimezone().isoformat(timespec="seconds")
                doorbell_seen = in_visit
                last_motion_at = now
                event_id = timestamp()
                before_frame = baseline.copy()
                before_photo_path = PHOTO_DIR / f"delivery_{event_id}_before.jpg"
                motion_photo_path = PHOTO_DIR / f"delivery_{event_id}_motion.jpg"
                save_photo(before_frame, before_photo_path)
                save_photo(frame, motion_photo_path)
                print(f"\n[모션 감지] {event_started_at} 사진 저장: {motion_photo_path.name}")

            elif event_active:
                doorbell_seen = doorbell_seen or in_visit
                if moving or in_visit:  # 초인종 대화 중에는 이벤트를 끝내지 않음
                    last_motion_at = now

                if now - last_motion_at >= QUIET_SECONDS:
                    after_frame = frame.copy()
                    after_photo_path = PHOTO_DIR / f"delivery_{event_id}_after.jpg"
                    save_photo(after_frame, after_photo_path)

                    ended_utc = datetime.now(timezone.utc)
                    stay_seconds = max(0.0, (ended_utc - event_started_utc).total_seconds() - QUIET_SECONDS)
                    comparison = compare_scenes(before_frame, after_frame)
                    record = {
                        "event_id": event_id,
                        "started_at": event_started_at,
                        "ended_at": ended_utc.astimezone().isoformat(timespec="seconds"),
                        "before_photo": str(before_photo_path),
                        "motion_photo": str(motion_photo_path),
                        "after_photo": str(after_photo_path),
                        "quiet_seconds": QUIET_SECONDS,
                        "stay_seconds": round(stay_seconds, 1),            # 움직임 시작~마지막 움직임
                        "doorbell_during_event": doorbell_seen,
                        **comparison,
                    }
                    threading.Thread(
                        target=finish_event,
                        args=(firebase, gemini, record,
                              [before_photo_path, motion_photo_path, after_photo_path],
                              {"startedAtTs": event_started_utc, "endedAtTs": ended_utc}),
                        daemon=True,
                    ).start()

                    # 현재 장면을 새 기준으로 바꿔 같은 물체를 반복 알림하지 않도록 합니다.
                    baseline = after_frame.copy()
                    last_baseline_at = now
                    previous_gray = current_gray
                    event_active = False
                    before_frame = None
                    motion_photo_path = None
                    before_photo_path = None
                    time.sleep(POLL_INTERVAL_SEC)
                    continue

            # 조용한 상태가 이어지면 기준 장면을 새로 잡음.
            # 기준이 몇 시간 전 장면이면 햇빛·조명 변화만으로도 '새 물체 후보'가 계속 나오기 때문.
            if moving:
                last_seen_motion = now
            elif (not event_active and now - last_seen_motion >= BASELINE_REFRESH_SEC
                  and now - last_baseline_at >= BASELINE_REFRESH_SEC):
                baseline = frame.copy()
                last_baseline_at = now

            previous_gray = current_gray
            time.sleep(POLL_INTERVAL_SEC)

    except KeyboardInterrupt:
        print("\n[NUGO 카메라 감시] 종료합니다.")
    finally:
        camera.stop_recording()
        camera.close()


if __name__ == "__main__":
    main()